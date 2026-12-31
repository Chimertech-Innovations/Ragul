import asyncio
import base64
import io
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

import httpx
from gtts import gTTS

from ..config import settings
from ..llm.addressing import normalize_owner_name

logger = logging.getLogger("ragul_tts")

# Per-language TTS voice/provider configuration map (en, ta, tanglish, hinglish, plus hi).
# Uses natural MALE neural voices via edge-tts by default; gTTS is last-resort fallback.
# Env overrides are read dynamically in resolve_tts_config() so changes apply cleanly at runtime.
TTS_VOICE_CONFIG: Dict[str, Dict[str, Any]] = {
    "en": {
        "provider": "edge_tts",
        "voice": "en-IN-PrabhatNeural",
        "model": "gpt-4o-mini-tts",
        "rate": "+0%",
        "pitch": "-2Hz",
        "gtts_lang": "en",
        "gtts_tld": "co.in",
        "env_prefix": "EN",
        "fallback_lang": "en",
    },
    "ta": {
        "provider": "edge_tts",
        "voice": "ta-IN-ValluvarNeural",
        "model": "gpt-4o-mini-tts",
        "rate": "+2%",
        "pitch": "+0Hz",
        "gtts_lang": "ta",
        "gtts_tld": "com",
        "env_prefix": "TA",
        "fallback_lang": "ta",
    },
    "hi": {
        "provider": "edge_tts",
        "voice": "hi-IN-MadhurNeural",
        "model": "gpt-4o-mini-tts",
        "rate": "+2%",
        "pitch": "+0Hz",
        "gtts_lang": "hi",
        "gtts_tld": "com",
        "env_prefix": "HI",
        "fallback_lang": "hi",
    },
    "tanglish": {
        "provider": "edge_tts",
        "voice": "ta-IN-ValluvarNeural",
        "model": "gpt-4o-mini-tts",
        "rate": "+2%",
        "pitch": "+0Hz",
        "gtts_lang": "ta",
        "gtts_tld": "com",
        "env_prefix": "TANGLISH",
        "fallback_lang": "en",
    },
    "hinglish": {
        "provider": "edge_tts",
        "voice": "hi-IN-MadhurNeural",
        "model": "gpt-4o-mini-tts",
        "rate": "+2%",
        "pitch": "+0Hz",
        "gtts_lang": "hi",
        "gtts_tld": "com",
        "env_prefix": "HINGLISH",
        "fallback_lang": "en",
    },
}

_TAMIL_CHAR_RE = re.compile(r"[\u0B80-\u0BFF]")
_DEVANAGARI_CHAR_RE = re.compile(r"[\u0900-\u097F]")
_EMOJI_RE = re.compile(
    r"[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0F\u200D\u200B]"
)
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:\-]+\|[\s|:\-]*$")

_TANGLISH_TO_TAMIL: Dict[str, str] = {
    "vanakkam": "வணக்கம்",
    "vanakam": "வணக்கம்",
    "vanakom": "வணக்கம்",
    "vannakam": "வணக்கம்",
    "vankam": "வணக்கம்",
    "naan": "நான்",
    "nan": "நான்",
    "unga": "உங்க",
    "ungal": "உங்கள்",
    "ungalukku": "உங்களுக்கு",
    "ungaluku": "உங்களுக்கு",
    "enaku": "எனக்கு",
    "enakku": "எனக்கு",
    "namma": "நம்ம",
    "inaiku": "இன்னைக்கு",
    "inniku": "இன்னைக்கு",
    "inru": "இன்று",
    "netru": "நேற்று",
    "enna": "என்ன",
    "entha": "எந்த",
    "eppadi": "எப்படி",
    "epdi": "எப்படி",
    "irukku": "இருக்கு",
    "eruku": "இருக்கு",
    "irukken": "இருக்கேன்",
    "irukinga": "இருக்கீங்க",
    "irukkinga": "இருக்கீங்க",
    "iruka": "இருக்கா",
    "irukka": "இருக்கா",
    "irukanga": "இருக்காங்க",
    "illa": "இல்லை",
    "illai": "இல்லை",
    "sollunga": "சொல்லுங்க",
    "sollu": "சொல்லு",
    "solu": "சொல்லு",
    "paal": "பால்",
    "pal": "பால்",
    "maadu": "மாடு",
    "madu": "மாடு",
    "maadugal": "மாடுகள்",
    "maatum": "மாடும்",
    "pasu": "பசு",
    "theevanam": "தீவனம்",
    "kudunga": "கொடுங்க",
    "kidaikkala": "கிடைக்கல",
    "nalla": "நல்ல",
    "konjam": "கொஞ்சம்",
    "kelunga": "கேளுங்க",
    "kelvigalukku": "கேள்விகளுக்கு",
    "thirumbi": "திரும்பி",
    "venum": "வேணும்",
    "paaka": "பார்க்க",
    "panna": "பண்ண",
    "pannanum": "பண்ணனும்",
    "pannunga": "பண்ணுங்க",
    "edhuvum": "எதுவும்",
    "aagarathula": "ஆகுறதுல",
    "romba": "ரொம்ப",
    "kammi": "கம்மி",
    "kammiya": "கம்மியா",
    "kuraivu": "குறைவு",
    "evlo": "எவ்வளவு",
    "evvalavu": "எவ்வளவு",
    "thaan": "தான்",
    "ippo": "இப்போ",
    "pathi": "பற்றி",
    "matrum": "மற்றும்",
    "moolam": "மூலம்",
    "nadandhuchu": "நடந்துச்சு",
    "kadaisi": "கடைசி",
    "anru": "அன்று",
    "indha": "இந்த",
    "keezha": "கீழ",
    "ella": "எல்லா",
    "vishayam": "விஷயம்",
    "odane": "உடனே",
    "udambu": "உடம்பு",
    "melinja": "மெலிஞ்ச",
    "oda": "ஓட",
    "ulla": "உள்ள",
    "dhaan": "தான்",
    "aagirukku": "ஆகியிருக்கு",
    "aagala": "ஆகல",
    "aagavillai": "ஆகவில்லை",
    "intha": "இந்த",
    "innum": "இன்னும்",
    "mudiyathu": "முடியாது",
    "mudiyala": "முடியல",
    "vivaram": "விவரம்",
    "sariya": "சரியா",
    "paakiren": "பார்க்கிறேன்",
    "udane": "உடனே",
    "ovvoru": "ஒவ்வொரு",
    "kalai": "காலை",
    "maalai": "மாலை",
    "kudupen": "கொடுப்பேன்",
    "maari": "மாதிரி",
    "vera": "வேற",
    "edhavum": "ஏதாவது",
    "ellam": "எல்லாம்",
    "ellame": "எல்லாமே",
}

_TANGLISH_MARKERS = frozenset(_TANGLISH_TO_TAMIL.keys()) - {"ella", "oda"}

_TANGLISH_SUFFIX_MAP: Dict[str, str] = {
    "la": "ல",
    "ku": "க்கு",
    "ah": "ஆ",
    "oda": "ஓட",
    "um": "உம்",
}

_HINGLISH_TO_HINDI: Dict[str, str] = {
    "namaste": "नमस्ते",
    "namasthe": "नमस्ते",
    "namaskar": "नमस्कार",
    "hoon": "हूँ",
    "hun": "हूँ",
    "aapka": "आपका",
    "aapki": "आपकी",
    "aapke": "आपके",
    "aaj": "आज",
    "kal": "कल",
    "kya": "क्या",
    "hai": "है",
    "hain": "हैं",
    "nahi": "नहीं",
    "nahin": "नहीं",
    "gaay": "गाय",
    "gai": "गाय",
    "doodh": "दूध",
    "dudh": "दूध",
    "kitna": "कितना",
    "kitni": "कितनी",
    "kaise": "कैसे",
    "kaisi": "कैसी",
    "koi": "कोई",
    "mila": "मिला",
    "mili": "मिली",
    "mile": "मिले",
    "chahiye": "चाहिए",
    "mein": "में",
    "ka": "का",
    "ki": "की",
    "ke": "के",
    "ko": "को",
    "se": "से",
    "abhi": "अभी",
    "kam": "कम",
    "aur": "और",
    "theek": "ठीक",
    "thik": "ठीक",
    "chal": "चल",
    "raha": "रहा",
    "rahi": "रही",
    "rahe": "रहे",
    "godown": "गोदाम",
    "dawai": "दवाई",
    "dawa": "दवा",
    "batao": "बताओ",
    "btao": "बताओ",
    "bataiye": "बताइए",
    "sawal": "सवाल",
    "sawalon": "सवालों",
    "madad": "मदद",
    "liya": "लिया",
    "liye": "लिए",
    "ya": "या",
    "bhi": "भी",
    "iss": "इस",
    "kaam": "काम",
    "par": "पर",
    "tha": "था",
    "thi": "थी",
    "hui": "हुई",
    "hua": "हुआ",
    "yeh": "यह",
    "ye": "यह",
    "woh": "वह",
    "wo": "वह",
    "sahi": "सही",
    "bahut": "बहुत",
    "accha": "अच्छा",
    "acchi": "अच्छी",
    "paani": "पानी",
    "chara": "चारा",
    "kuch": "कुछ",
    "sab": "सब",
    "ghar": "घर",
    "kab": "कब",
    "kahan": "कहाँ",
    "kyun": "क्यों",
    "zyada": "ज़्यादा",
    "wali": "वाली",
    "wala": "वाला",
    "wale": "वाले",
    "hoga": "होगा",
    "hogi": "होगी",
    "kisi": "किसी",
    "kripya": "कृपया",
    "pashu": "पशु",
    "bimari": "बीमारी",
    "ilaj": "इलाज",
    "bacha": "बचा",
    "baki": "बाकी",
    "khabar": "खबर",
    "darj": "दर्ज",
    "aakhiri": "आखिरी",
    "tak": "तक",
    "na": "ना",
    "purani": "पुरानी",
    "galat": "गलत",
    "sakta": "सकता",
    "kiya": "किया",
    "gaya": "गया",
    "karke": "करके",
    "dobara": "दोबारा",
    "poochein": "पूछें",
    "shuru": "शुरू",
    "karein": "करें",
    "taaki": "ताकि",
    "doosri": "दूसरी",
    "bata": "बता",
    "dijiye": "दीजिए",
    "turant": "तुरंत",
    "kar": "कर",
    "dunga": "दूँगा",
    "aapko": "आपको",
    "batayein": "बताइए",
    "doon": "दूँ",
    "dekhna": "देखना",
    "chahte": "चाहते",
    "waqt": "वक्त",
    "wakt": "वक्त",
    "karna": "करना",
    "hota": "होता",
    "hoti": "होती",
    "hote": "होते",
    "lekin": "लेकिन",
    "isliye": "इसलिए",
}

# Excluded from unconditional replacement to avoid corrupting English words like "is"/"the"/"main".
_HINGLISH_MARKERS = frozenset(_HINGLISH_TO_HINDI.keys()) - {"par", "kam", "se", "ye", "wo", "ka", "ki", "ke", "ko"}

_UNIT_WORDS: Dict[str, Dict[str, str]] = {
    "en": {
        "rupees_per_day": "rupees per day",
        "rupees": "rupees",
        "liters": "liters",
        "kg": "kilograms",
        "g": "grams",
        "ml": "milliliters",
        "percent": "percent",
        "out_of": "out of",
        "deg_f": "degrees Fahrenheit",
        "deg_c": "degrees Celsius",
        "below": "below",
        "above": "above",
        "upto": "up to",
        "atleast": "at least",
        "to": "to",
        "na": "not available",
        "eg": "for example",
        "ie": "that is",
        "etc": "and so on",
    },
    "ta": {
        "rupees_per_day": "ரூபாய் ஒரு நாளுக்கு",
        "rupees": "ரூபாய்",
        "liters": "லிட்டர்",
        "kg": "கிலோகிராம்",
        "g": "கிராம்",
        "ml": "மில்லிலிட்டர்",
        "percent": "சதவீதம்",
        "out_of": "இல்",
        "deg_f": "டிகிரி பாரன்ஹீட்",
        "deg_c": "டிகிரி செல்சியஸ்",
        "below": "குறைவாக",
        "above": "மேல்",
        "upto": "வரை",
        "atleast": "குறைந்தபட்சம்",
        "to": "முதல்",
        "na": "தகவல் இல்லை",
        "eg": "உதாரணமாக",
        "ie": "அதாவது",
        "etc": "மற்றும் பல",
    },
    "hi": {
        "rupees_per_day": "रुपये प्रति दिन",
        "rupees": "रुपये",
        "liters": "लीटर",
        "kg": "किलोग्राम",
        "g": "ग्राम",
        "ml": "मिलीलीटर",
        "percent": "प्रतिशत",
        "out_of": "में से",
        "deg_f": "डिग्री फ़ारेनहाइट",
        "deg_c": "डिग्री सेल्सियस",
        "below": "से कम",
        "above": "से अधिक",
        "upto": "तक",
        "atleast": "कम से कम",
        "to": "से",
        "na": "उपलब्ध नहीं",
        "eg": "उदाहरण के लिए",
        "ie": "अर्थात",
        "etc": "आदि",
    },
}


def normalize_tts_language(language: Optional[str]) -> str:
    """Normalizes a language identifier into one of: en, ta, hi, tanglish, hinglish."""
    raw = (language or "en").strip().lower()
    if raw == "tanglish":
        return "tanglish"
    if raw == "hinglish":
        return "hinglish"
    if raw in {"ta", "tamil"} or raw.startswith("ta-") or raw.startswith("ta_"):
        return "ta"
    if raw in {"hi", "hindi"} or raw.startswith("hi-") or raw.startswith("hi_"):
        return "hi"
    return "en"


def _strip_markdown_and_emojis(text: str) -> str:
    """Strips markdown syntax, tables, bullets, URLs, code blocks, emojis, and leaked prompt notes."""
    clean = re.sub(r"\(\s*no\s+emoji[^)]*\)", "", text, flags=re.IGNORECASE)
    clean = re.sub(r"```[\s\S]*?```", "", clean)
    clean = re.sub(r"\[(.*?)\]\([^)]*\)", r"\1", clean)
    clean = re.sub(r"https?://\S+", "", clean)
    clean = _EMOJI_RE.sub("", clean)
    clean = clean.replace("\r\n", "\n").replace("\r", "\n")

    processed_lines = []
    for raw_line in clean.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _TABLE_SEP_RE.match(line):
            continue
        # Convert markdown table row pipes to natural spoken pauses
        if "|" in line:
            cells = [c.strip() for c in line.strip("|").split("|") if c.strip()]
            line = ", ".join(cells)
        # Strip heading markers, blockquotes, and bullet prefixes
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^>\s*", "", line)
        line = re.sub(r"^(?:[•◦▪▸→✓✔✗✘\-*]|\d+[.)])\s+", "", line)
        # Strip remaining inline markdown / bullet symbols; turn identifier underscores into spaces
        line = re.sub(r"_{2,}", "", line)
        line = re.sub(r"(?<=\w)_(?=\w)", " ", line)
        line = re.sub(r"[•◦▪▸→✓✔✗✘*_#`~|]", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        if line[-1] not in ".!?,;:।":
            line += "."
        processed_lines.append(line)

    return " ".join(processed_lines).strip()


def _normalize_numbers_and_units(text: str, lang_key: str) -> str:
    """Converts symbols, IDs, time ranges, and compact units into speakable phrases."""
    unit_lang = "ta" if lang_key == "ta" else ("hi" if lang_key == "hi" else "en")
    u = _UNIT_WORDS[unit_lang]

    s = text
    # Strip HTML leftovers if any
    s = re.sub(r"</?[a-zA-Z][^>]*>", " ", s)

    # Expand common cattle / camera codes: COW001, COW 8, COW-8 -> Cow 1 / Cow 8; CAM01, CAM 2 -> Camera 1 / Camera 2
    s = re.sub(
        r"\bCOW[\s_-]*0*(\d+)\b",
        lambda m: f"Cow {int(m.group(1))}",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\bCAM[\s_-]*0*(\d+)\b",
        lambda m: f"Camera {int(m.group(1))}",
        s,
        flags=re.IGNORECASE,
    )

    # Time ranges: 05:00 AM - 07:30 AM -> 5:00 AM to 7:30 AM
    s = re.sub(
        r"\b0?(\d{1,2}:\d{2}\s*(?:AM|PM))\s*[–—-]\s*0?(\d{1,2}:\d{2}\s*(?:AM|PM))\b",
        rf"\1 {u['to']} \2",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\b0(\d:\d{2}\s*(?:AM|PM))\b", r"\1", s, flags=re.IGNORECASE)

    # Numeric ranges: 8–10, 14-15L -> 8 to 10, 14 to 15L (skip ISO dates like 2026-12-31)
    s = re.sub(
        r"(?<!\d-)(?<!\d/)\b(\d{1,3}(?:\.\d+)?)\s*[–—-]\s*(\d{1,3}(?:\.\d+)?)(?!-\d|/\d)(?=\s*(?:[A-Za-z%]|\b))",
        rf"\1 {u['to']} \2",
        s,
    )

    # Currency: Rs. 350/day, ₹350
    s = re.sub(
        r"(?:Rs\.?|INR|₹)\s*(\d[\d,]*(?:\.\d+)?)\s*/\s*day\b",
        lambda m: f"{m.group(1).replace(',', '')} {u['rupees_per_day']}",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(?:Rs\.?|INR|₹)\s*(\d[\d,]*(?:\.\d+)?)",
        lambda m: f"{m.group(1).replace(',', '')} {u['rupees']}",
        s,
        flags=re.IGNORECASE,
    )

    # Temperatures: 101.5°F, 38.5°C
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*°\s*F\b",
        rf"\1 {u['deg_f']}",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*°\s*C\b",
        rf"\1 {u['deg_c']}",
        s,
        flags=re.IGNORECASE,
    )

    # Comparison symbols before numbers (including Unicode ≥ / ≤)
    s = re.sub(r"(?:>=|≥)\s*(\d[\d,]*(?:\.\d+)?)", rf"{u['atleast']} \1", s)
    s = re.sub(r"(?:<=|≤)\s*(\d[\d,]*(?:\.\d+)?)", rf"{u['upto']} \1", s)
    s = re.sub(r">\s*(\d[\d,]*(?:\.\d+)?)", rf"{u['above']} \1", s)
    s = re.sub(r"<\s*(\d[\d,]*(?:\.\d+)?)", rf"{u['below']} \1", s)

    # Percentages
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", rf"\1 {u['percent']}", s)

    # Score ratios: 3.5 / 5.0 -> "3.5 out of 5" (EN), "5 இல் 3.5" (TA), "5 में से 3.5" (HI)
    if unit_lang in {"ta", "hi"}:
        s = re.sub(
            r"(\d+(?:\.\d+)?)\s*/\s*(\d+)(?:\.0+)?\b",
            rf"\2 {u['out_of']} \1",
            s,
        )
    else:
        s = re.sub(
            r"(\d+(?:\.\d+)?)\s*/\s*(\d+)(?:\.0+)?\b",
            rf"\1 {u['out_of']} \2",
            s,
        )

    def _unit_word(num_str: str, key: str) -> str:
        word = u[key]
        if unit_lang == "en":
            try:
                if float(num_str) == 1.0 and word.endswith("s"):
                    return word[:-1]
            except ValueError:
                pass
        return word

    # Units (liters, kg, g, ml) with singular handling for English "1 kilogram" etc.
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*(?:litres?|liters?|ltrs?|L)\b",
        lambda m: f"{m.group(1)} {_unit_word(m.group(1), 'liters')}",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*(?:kgs?|kilograms?)\b",
        lambda m: f"{m.group(1)} {_unit_word(m.group(1), 'kg')}",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*(?:gms?|grams?|g)\b",
        lambda m: f"{m.group(1)} {_unit_word(m.group(1), 'g')}",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(\d+(?:\.\d+)?)\s*(?:mls?|millilitres?|milliliters?)\b",
        lambda m: f"{m.group(1)} {_unit_word(m.group(1), 'ml')}",
        s,
        flags=re.IGNORECASE,
    )

    # Abbreviations
    s = re.sub(r"\bN/A\b", u["na"], s, flags=re.IGNORECASE)
    s = re.sub(r"\be\.g\.", u["eg"], s, flags=re.IGNORECASE)
    s = re.sub(r"\bi\.e\.", u["ie"], s, flags=re.IGNORECASE)
    s = re.sub(r"\betc\.", u["etc"], s, flags=re.IGNORECASE)

    # Replace decorative dashes with smooth pauses
    s = re.sub(r"\s*[–—]\s*", ", ", s)
    # Remove redundant periods directly after commas or double punctuation
    s = re.sub(r":\.", ":", s)
    s = re.sub(r",\.", ",", s)
    s = re.sub(r"\.{2,}", ".", s)
    s = re.sub(r"\s+([,.!?;:])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _transliterate_romanized_tokens(
    text: str,
    vocab: Dict[str, str],
    markers: frozenset,
    protected_tokens: Tuple[str, ...] = (),
    suffix_map: Optional[Dict[str, str]] = None,
    contextual_main_word: Optional[str] = None,
) -> str:
    """Selectively converts common Romanized Tanglish/Hinglish tokens to native script."""
    lower_words = set(re.findall(r"[a-zA-Z]+", text.lower()))
    if not (lower_words & markers):
        return text

    protected_map: Dict[str, str] = {}
    out = text
    for idx, tok in enumerate(protected_tokens):
        if tok:
            placeholder = f"__TTSKEEP{idx}__"
            out = re.sub(
                rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])",
                placeholder,
                out,
            )
            protected_map[placeholder] = tok

    # Handle hyphenated suffixes like farm-la, ready-ah, question-ah, Cow 1-ku
    if suffix_map:
        def _replace_suffix(match: re.Match) -> str:
            stem = match.group(1)
            suf = match.group(2).lower()
            mapped_suf = suffix_map.get(suf)
            if not mapped_suf:
                return match.group(0)
            return f"{stem} {mapped_suf}"

        suf_pattern = "|".join(re.escape(k) for k in suffix_map.keys())
        out = re.sub(rf"(\w+)-({suf_pattern})\b", _replace_suffix, out, flags=re.IGNORECASE)

    # Convert unambiguous vocabulary words (with repeat-collapsed fallback for typos like vannakam -> vanakam)
    canonical_vocab = {re.sub(r"([a-z])\1+", r"\1", k): v for k, v in vocab.items()}

    def _replace_word(match: re.Match) -> str:
        word = match.group(0)
        wl = word.lower()
        if wl in vocab:
            return vocab[wl]
        collapsed = re.sub(r"([a-z])\1+", r"\1", wl)
        return canonical_vocab.get(collapsed, word)

    out = re.sub(r"\b[A-Za-z]+\b", _replace_word, out)

    # Replace "main" -> "मैं" only when clearly used as Hinglish pronoun
    if contextual_main_word:
        out = re.sub(
            r"\bmain\b(?=\s+(?:[\u0900-\u097F]|RAGUL\b|your\b))",
            contextual_main_word,
            out,
            flags=re.IGNORECASE,
        )

    for placeholder, orig in protected_map.items():
        out = out.replace(placeholder, orig)

    return re.sub(r"\s+", " ", out).strip()


def build_speech_text(
    text: str,
    lang: str = "en",
    owner_name: Optional[str] = None,
) -> str:
    """
    Prepares clean, natural-sounding text for TTS playback:
    - Strips markdown, tables, bullets, URLs, emojis, and leaked prompt notes.
    - Normalizes compact numbers, currencies, temperatures, IDs, and units.
    - Converts common Romanized Tanglish/Hinglish tokens to native script so
      they are spoken by a matching voice instead of mangled by an English or
      mismatched Devanagari voice.
    """
    if not text:
        return ""

    lang_key = normalize_tts_language(lang)
    safe_owner = normalize_owner_name(owner_name)
    protected: Tuple[str, ...] = (safe_owner,) if safe_owner else ()

    clean = _strip_markdown_and_emojis(text)
    if not clean:
        return ""

    clean = _normalize_numbers_and_units(clean, lang_key)

    if lang_key == "tanglish":
        clean = _transliterate_romanized_tokens(
            clean,
            vocab=_TANGLISH_TO_TAMIL,
            markers=_TANGLISH_MARKERS,
            protected_tokens=protected,
            suffix_map=_TANGLISH_SUFFIX_MAP,
        )
    elif lang_key == "hinglish":
        clean = _transliterate_romanized_tokens(
            clean,
            vocab=_HINGLISH_TO_HINDI,
            markers=_HINGLISH_MARKERS,
            protected_tokens=protected,
            contextual_main_word="मैं",
        )

    return clean.strip()


def clean_text_for_tts(text: str) -> str:
    """Backward-compatible wrapper around build_speech_text using English normalization."""
    return build_speech_text(text, lang="en")


def resolve_tts_config(
    language: Optional[str] = "en",
    speech_text: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolves the effective per-language TTS provider/voice config from
    TTS_VOICE_CONFIG + environment overrides, matching voice script to text
    and safely falling back to gTTS if a neural provider key/voice is unavailable.
    """
    requested_lang = normalize_tts_language(language)
    base = TTS_VOICE_CONFIG.get(requested_lang, TTS_VOICE_CONFIG["en"])
    text_sample = speech_text or ""

    has_tamil = bool(_TAMIL_CHAR_RE.search(text_sample))
    has_devanagari = bool(_DEVANAGARI_CHAR_RE.search(text_sample))

    # Route voice language to match actual output script so Romanized/English text
    # is never fed straight into a mismatched Indic voice.
    if text_sample:
        if has_tamil and requested_lang not in {"ta", "tanglish"}:
            voice_key = "ta"
        elif has_devanagari and requested_lang not in {"hi", "hinglish"}:
            voice_key = "hi"
        elif requested_lang in {"tanglish", "ta"} and not has_tamil:
            voice_key = "en"
        elif requested_lang in {"hinglish", "hi"} and not has_devanagari:
            voice_key = "en"
        else:
            voice_key = requested_lang
    else:
        voice_key = requested_lang

    entry = TTS_VOICE_CONFIG.get(voice_key, base)
    prefix = entry["env_prefix"]

    global_provider = os.getenv("TTS_PROVIDER", "").strip().lower()
    if not global_provider:
        engine_setting = os.getenv("TTS_ENGINE", getattr(settings, "TTS_ENGINE", "edge_tts")).strip().lower()
        global_provider = "edge_tts" if engine_setting in {"", "browser_native", "edge", "edge-tts", "edge_tts"} else engine_setting

    provider = os.getenv(f"TTS_PROVIDER_{prefix}", global_provider or entry["provider"]).strip().lower()
    if provider in {"", "browser_native", "edge", "edge-tts", "edge_tts"}:
        provider = "edge_tts"

    voice = os.getenv(f"TTS_VOICE_{prefix}", entry["voice"]).strip()
    model = os.getenv(f"TTS_MODEL_{prefix}", entry["model"]).strip()
    rate = os.getenv(f"TTS_RATE_{prefix}", os.getenv("TTS_RATE", entry.get("rate", "+2%"))).strip() or "+2%"
    pitch = os.getenv(f"TTS_PITCH_{prefix}", os.getenv("TTS_PITCH", entry.get("pitch", "+0Hz"))).strip() or "+0Hz"
    gtts_lang = entry["gtts_lang"]
    gtts_tld = os.getenv(f"TTS_GTTS_TLD_{prefix}", entry["gtts_tld"]).strip() or entry["gtts_tld"]

    fallback_used = False
    fallback_reason: Optional[str] = None

    if provider == "openai":
        api_key = (os.getenv("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", "")).strip()
        if not api_key or not voice:
            fallback_used = True
            fallback_reason = "missing_openai_key_or_voice"
            provider = "gtts"
    elif provider == "elevenlabs":
        api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
        voice_id = os.getenv(f"ELEVENLABS_VOICE_ID_{prefix}", os.getenv("ELEVENLABS_VOICE_ID", "")).strip()
        if not api_key or not voice_id:
            fallback_used = True
            fallback_reason = "missing_elevenlabs_key_or_voice"
            provider = "gtts"
        else:
            voice = voice_id
    elif provider == "edge_tts":
        try:
            import edge_tts  # noqa: F401
        except ImportError:
            fallback_used = True
            fallback_reason = "edge_tts_not_installed"
            provider = "gtts"
    elif provider != "gtts":
        fallback_used = True
        fallback_reason = f"unsupported_provider:{provider}"
        provider = "gtts"

    return {
        "requested_language": requested_lang,
        "voice_language": voice_key,
        "provider": provider,
        "voice": voice if provider != "gtts" else f"gtts:{gtts_lang}-{gtts_tld}",
        "model": model,
        "rate": rate,
        "pitch": pitch,
        "gtts_lang": gtts_lang,
        "gtts_tld": gtts_tld,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
    }


class TTSEngine:
    """
    Multilingual Text-to-Speech Adapter supporting:
    - Natural male neural voices via edge-tts (en, ta, hi, tanglish, hinglish)
    - Natural speech-text normalization via build_speech_text
    - Last-resort fallback to gTTS only when edge-tts fails or times out
    - Binary MP3 streaming via HTTP and WebSockets
    """

    def __init__(self):
        self.engine_type = os.getenv("TTS_ENGINE", getattr(settings, "TTS_ENGINE", "edge_tts"))
        logger.info("[TTS] Initialized TTS Engine (Mode: %s)", self.engine_type)

    def clean_text(self, text: str) -> str:
        return clean_text_for_tts(text)

    def prepare_speech_text(
        self,
        text: str,
        language: str = "en",
        owner_name: Optional[str] = None,
    ) -> str:
        return build_speech_text(text, lang=language, owner_name=owner_name)

    def _synthesize_gtts_sync(self, speech_text: str, gtts_lang: str, gtts_tld: str) -> Optional[bytes]:
        try:
            tts = gTTS(text=speech_text, lang=gtts_lang, tld=gtts_tld)
            fp = io.BytesIO()
            tts.write_to_fp(fp)
            return fp.getvalue()
        except Exception as exc:
            logger.error("[TTS] gTTS synthesis failed (lang=%s, tld=%s): %s", gtts_lang, gtts_tld, exc)
            return None

    async def _synthesize_openai(self, speech_text: str, model: str, voice: str) -> Optional[bytes]:
        api_key = (os.getenv("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", "")).strip()
        if not api_key:
            return None
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    "https://api.openai.com/v1/audio/speech",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model or "gpt-4o-mini-tts",
                        "voice": voice or "alloy",
                        "input": speech_text,
                        "response_format": "mp3",
                    },
                )
                if resp.status_code == 200:
                    return resp.content
                logger.warning("[TTS] OpenAI TTS returned status %s", resp.status_code)
                return None
        except Exception as exc:
            logger.warning("[TTS] OpenAI TTS error, falling back to gTTS: %s", exc)
            return None

    async def _synthesize_elevenlabs(self, speech_text: str, voice_id: str) -> Optional[bytes]:
        api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
        if not api_key or not voice_id:
            return None
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
                    headers={
                        "xi-api-key": api_key,
                        "Content-Type": "application/json",
                    },
                    json={
                        "text": speech_text,
                        "model_id": os.getenv("ELEVENLABS_MODEL_ID", "eleven_multilingual_v2"),
                    },
                )
                if resp.status_code == 200:
                    return resp.content
                logger.warning("[TTS] ElevenLabs TTS returned status %s", resp.status_code)
                return None
        except Exception as exc:
            logger.warning("[TTS] ElevenLabs TTS error, falling back to gTTS: %s", exc)
            return None

    async def _synthesize_edge(
        self,
        speech_text: str,
        voice: str,
        rate: str = "+0%",
        pitch: str = "+0Hz",
    ) -> Optional[bytes]:
        timeout_s = float(os.getenv("TTS_TIMEOUT_SECONDS", "35.0"))

        async def _stream() -> bytes:
            import edge_tts

            communicate = edge_tts.Communicate(
                text=speech_text,
                voice=voice,
                rate=rate,
                pitch=pitch,
            )
            buf = bytearray()
            async for chunk in communicate.stream():
                if chunk.get("type") == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                audio_bytes = await asyncio.wait_for(_stream(), timeout=timeout_s)
                if audio_bytes:
                    return audio_bytes
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.35)
        logger.warning("[TTS] edge-tts failed after retry (voice=%s), falling back to gTTS: %s", voice, last_exc)
        return None

    async def synthesize_with_meta(
        self,
        text: str,
        language: str = "en",
        owner_name: Optional[str] = None,
    ) -> Tuple[Optional[bytes], Dict[str, Any]]:
        """Builds speech_text, resolves per-language provider/voice, synthesizes MP3 with safe fallback."""
        speech_text = build_speech_text(text, lang=language, owner_name=owner_name)
        meta = resolve_tts_config(language=language, speech_text=speech_text)
        meta["speech_text"] = speech_text

        if not speech_text:
            return None, meta

        audio_bytes: Optional[bytes] = None
        provider = meta["provider"]

        if provider == "openai":
            audio_bytes = await self._synthesize_openai(speech_text, meta["model"], meta["voice"])
        elif provider == "elevenlabs":
            audio_bytes = await self._synthesize_elevenlabs(speech_text, meta["voice"])
        elif provider == "edge_tts":
            audio_bytes = await self._synthesize_edge(
                speech_text,
                meta["voice"],
                rate=meta.get("rate", "+2%"),
                pitch=meta.get("pitch", "+0Hz"),
            )

        if audio_bytes is None:
            if provider != "gtts":
                meta["fallback_used"] = True
                meta["fallback_reason"] = f"{provider}_synthesis_failed"
                meta["provider"] = "gtts"
                meta["voice"] = f"gtts:{meta['gtts_lang']}-{meta['gtts_tld']}"
            audio_bytes = await asyncio.to_thread(
                self._synthesize_gtts_sync,
                speech_text,
                meta["gtts_lang"],
                meta["gtts_tld"],
            )

        return audio_bytes, meta

    async def synthesize_speech(
        self,
        text: str,
        language: str = "en",
        owner_name: Optional[str] = None,
    ) -> Optional[bytes]:
        """Synthesizes text into MP3 audio bytes asynchronously."""
        audio_bytes, _ = await self.synthesize_with_meta(text, language=language, owner_name=owner_name)
        return audio_bytes

    async def synthesize(
        self,
        text: str,
        language: str = "en",
        owner_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Generates audio payload with base64 data and resolved voice metadata."""
        audio_bytes, meta = await self.synthesize_with_meta(text, language=language, owner_name=owner_name)
        b64_audio = base64.b64encode(audio_bytes).decode("utf-8") if audio_bytes else None

        return {
            "text": meta["speech_text"],
            "language": meta["requested_language"],
            "voice_language": meta["voice_language"],
            "provider": meta["provider"],
            "voice": meta["voice"],
            "fallback_used": meta["fallback_used"],
            "audio_format": "mp3",
            "audio_base64": b64_audio,
            "has_audio": audio_bytes is not None,
        }


tts_engine = TTSEngine()

import os
import datetime
import json
import logging
import re
from typing import Dict, Any, Tuple, Optional, List
from .client import llm_client
from .prompts import build_agent_messages, MAIN_SYSTEM_PROMPT, SECOND_PASS_SYNTHESIS_PROMPT
from ..tools.farm_tools import FARM_TOOLS, OPENAI_TOOLS, get_recent_bcs_records
from ..database.supabase_client import supabase_db
from ..knowledge.rag_engine import rag_engine

logger = logging.getLogger("ragul_agent_router")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        logger.warning("Invalid float for env %s=%r; using default %s", name, raw, default)
        return default


LOW_BCS_THRESHOLD = _env_float("BCS_LOW_THRESHOLD", 2.5)
ESTRUS_CONFIDENCE_THRESHOLD = _env_float("ESTRUS_CONFIDENCE_THRESHOLD", 0.85)

_LEAKED_NOTE_RE = re.compile(r"\(\s*no\s+emoji[^)]*\)", flags=re.IGNORECASE)
_CATTLE_TAG_RE = re.compile(r"\b(?:cow|cattle|tag)?\s*#?\s*(COW\d+|\d{2,6})\b", flags=re.IGNORECASE)
_BCS_QUERY_RE = re.compile(r"\b(bcs|body\s*condition|melinja|melinju|udambu|thin|lean)\b", flags=re.IGNORECASE)
_LOW_BCS_OVERRIDE_RE = re.compile(
    r"(?:"
    r"low[\s_-]*bcs|bcs[\s_-]*(?:<|less\s+than|below|under)\s*2\.?5|"
    r"under[\s_-]*conditioned|underconditioned|sick|health[\s_-]*warning[s]?|"
    r"kammiya|kammi|kuraivu|kuraiva|thin\s+cow[s]?|thin\s+cattle|lean|malnourished|weak"
    r")",
    re.IGNORECASE,
)

_TANGLISH_MARKERS = {
    "vanakkam", "epdi", "eppadi", "irukinga", "irukka", "irukku", "irukanga",
    "sollunga", "sollu", "enna", "entha", "paal", "maadu", "maadugal",
    "kudunga", "pannunga", "nalla", "inaiku", "inniku", "kammiya", "kammi",
    "kuraivu", "evlo", "evvalavu", "theevanam", "illa", "la", "oda", "ku",
    "unga", "romba", "konjam",
}

_HINGLISH_MARKERS = {
    "kya", "kaise", "kitna", "kitni", "hai", "hain", "gaay", "doodh",
    "kam", "batao", "bataiye", "aaj", "nahi",
}

INVENTORY_KEYWORDS = (
    "warehouse",
    "stock",
    "stok",
    "inventory",
    "bacha",
    "baki",
    "remaining",
    "available stock",
    "feed stock",
    "godown",
    "store room",
    "storeroom",
)


_INVENTORY_STOPWORDS = frozenset({
    "how", "much", "many", "is", "are", "was", "were", "left", "in", "of", "on", "at",
    "the", "a", "an", "our", "my", "your", "do", "we", "have", "check", "show", "give",
    "me", "tell", "what", "which", "any", "there", "here", "still", "total", "leftover",
    "warehouse", "godown", "store", "storeroom",
    "stock", "stok", "inventory", "available", "remaining", "balance", "level", "levels",
    "quantity", "qty", "item", "items", "feed", "please", "sir", "today", "now", "currently",
    "bacha", "baki", "hai", "hain", "kitna", "kitni", "mein", "ka", "ki", "ke", "kya",
    "irukku", "evlo", "evvalavu", "la", "unga", "namma", "ulla", "eruku", "theevanam",
})


_MASTITIS_QUERY_RE = re.compile(
    r"\b(mastitis|cmt|udder|quarter|quarters|quadmastest|somatic|scc)\b|மடிநோய்|मडी|थनैला|थनेला",
    re.IGNORECASE,
)
_MEDICATION_QUERY_RE = re.compile(
    r"\b(medication|medications|medicine|medicines|treatment|treatments|treated|antibiotic|antibiotics|drug|drugs|dosage|prescription)\b|மருந்து|சிகிச்சை|दवा|दवाई|इलाज|उपचार",
    re.IGNORECASE,
)
_VACCINATION_QUERY_RE = re.compile(
    r"\b(vaccination|vaccinations|vaccine|vaccines|vaccinated|immunization|immunisation|booster|shot|shots)\b|தடுப்பூசி|टीका|टीकाकरण|वैक्सीन",
    re.IGNORECASE,
)
_PREGNANCY_QUERY_RE = re.compile(
    r"\b(pregnancy|pregnant|gestation|conceived|conception|pregnancy\s+check|pregnancy\s+stage|pregnancy\s+monitoring)\b|சினை|கர்ப்பம்|गर्भ|गर्भवती|गाभिन",
    re.IGNORECASE,
)
_REPRO_QUERY_RE = re.compile(
    r"\b(breeding|bred|insemination|calving|calved|calve|pre[\s_-]?calving|post[\s_-]?calving|reproduction|reproductive|heat\s+record|heat\s+records|estrus\s+record|estrus\s+records)\b|கன்று|இனப்பெருக்கம்|ब्रीडिंग|ब्यात|प्रजनन",
    re.IGNORECASE,
)
_CAMERA_QUERY_RE = re.compile(
    r"\b(camera|cameras|cctv|cam\d+)\b|கேமரா|சிசிடிவி|कैमरा|कैमरे",
    re.IGNORECASE,
)


def _match_erp_fallback_tool(user_text: str) -> Optional[str]:
    """Deterministically maps ERP/camera/health questions to their read-only tool."""
    if not user_text:
        return None
    if _MASTITIS_QUERY_RE.search(user_text):
        return "get_mastitis_records"
    if _MEDICATION_QUERY_RE.search(user_text):
        return "get_medication_records"
    if _VACCINATION_QUERY_RE.search(user_text):
        return "get_vaccination_records"
    if _PREGNANCY_QUERY_RE.search(user_text):
        return "get_pregnancy_stage_records"
    if _REPRO_QUERY_RE.search(user_text):
        return "get_breeding_and_calving_records"
    if _CAMERA_QUERY_RE.search(user_text):
        return "get_cameras_status"
    return None


def _is_inventory_query(lower_text: str) -> bool:
    """Returns True when the user is asking about warehouse/inventory stock levels rather than manger CCTV feeding."""
    return any(kw in lower_text for kw in INVENTORY_KEYWORDS)


def _normalize_inventory_item_query(text: Optional[str]) -> Optional[str]:
    """Extracts a concise item name from natural-language warehouse queries, or None to list all stock."""
    if not text or not str(text).strip():
        return None
    cleaned = re.sub(r"[^\w\s-]", " ", str(text).lower())
    tokens = [tok for tok in cleaned.split() if len(tok) > 1 and tok not in _INVENTORY_STOPWORDS]
    if not tokens:
        return None
    return " ".join(tokens[:4])


def _extract_cattle_tag(text: str) -> Optional[str]:
    """Extracts a specific numeric tag (e.g. 1004, 1012) or prefixed cow ID (e.g. COW1004)."""
    match = _CATTLE_TAG_RE.search(text or "")
    return match.group(1) if match else None


def _normalize_language(user_text: str, detected_language: Optional[str] = None) -> str:
    """Normalizes language code to 'ta', 'tanglish', 'hi', 'hinglish', or 'en'."""
    raw = (detected_language or "").strip().lower()
    if raw in {"ta", "tamil"}:
        return "ta"
    if raw == "tanglish":
        return "tanglish"
    if raw in {"hi", "hindi"}:
        return "hi"
    if raw == "hinglish":
        return "hinglish"

    if any("\u0B80" <= ch <= "\u0BFF" for ch in user_text):
        return "ta"
    if any("\u0900" <= ch <= "\u097F" for ch in user_text):
        return "hi"

    tokens = set(re.findall(r"[a-zA-Z]+", user_text.lower()))
    if tokens & _TANGLISH_MARKERS:
        return "tanglish"
    if tokens & _HINGLISH_MARKERS:
        return "hinglish"
    return "en"


def _matches_target_language(text: str, lang: str) -> bool:
    """Verifies non-English responses contain expected script or language markers."""
    if not text or not text.strip():
        return False
    if lang == "en":
        return True
    if lang == "ta":
        return sum(1 for ch in text if "\u0B80" <= ch <= "\u0BFF") >= 8
    if lang == "hi":
        return sum(1 for ch in text if "\u0900" <= ch <= "\u097F") >= 8
    if lang == "tanglish":
        return len(set(re.findall(r"[a-zA-Z]+", text.lower())) & _TANGLISH_MARKERS) >= 2
    if lang == "hinglish":
        return len(set(re.findall(r"[a-zA-Z]+", text.lower())) & _HINGLISH_MARKERS) >= 2
    return True


def _filter_strict_low_bcs_result(tool_result: Dict[str, Any], threshold: float = LOW_BCS_THRESHOLD) -> Dict[str, Any]:
    """Enforces strict BCS < threshold across returned cattle and BCS record arrays."""
    cleaned = dict(tool_result)
    for key in ("sick_cattle", "low_bcs_cattle", "recent_bcs_records", "records", "cattle"):
        rows = cleaned.get(key)
        if isinstance(rows, list):
            kept: List[Any] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                score = row.get("bcs_score")
                if score is not None:
                    try:
                        if float(score) >= threshold:
                            continue
                    except (TypeError, ValueError):
                        pass
                kept.append(row)
            cleaned[key] = kept
            if key == "sick_cattle":
                cleaned["total_health_warnings"] = len(kept)
            elif key == "recent_bcs_records":
                cleaned["record_count"] = len(kept)
                cleaned["has_bcs_records"] = len(kept) > 0
    return cleaned


class AgentRouter:
    def normalize_dairy_phonetics(self, text: str) -> str:
        """Corrects acoustic STT speech misrecognitions to canonical dairy farming terms."""
        cleaned = text
        cleaned = re.sub(r'\bmeaning\s*[yb]\b', 'meaning of', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(my\s*statis|my\s*status|my\s*static|my\s*titis|mystatis|mystatus|mystatic|mass\s*status|mass\s*titis|masstatis|mastites|mustitis|must\s*titis|masteritis|master\s*status|master\s*this|mustard\s*is|mercedes|masturitis|masturitise|match\s*today|masturi\w*|masteri\w*|mastiti\w*|mastur\w*)\b', 'mastitis', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(quad\s*master|quad\s*mast\s*test|quad\s*my\s*test|god\s*master|card\s*master|court\s*master|quad\s*test)\b', 'quadmastest', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(in the form|the form|in form)\b', 'in the farm', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\bform\b', 'farm', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(capital|theatre|kettle|cattles)\b', 'cattle', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(rahul|ravel|raghav|raghul)\b', 'ragul', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(extra|is\s*trust|s\s*trust|east\s*rus|es\s*truss|is\s*trust|s\s*trus|s\s*stress|interest)\b', 'estrus', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(sai\s*lage|cy\s*lage|sil\s*age)\b', 'silage', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(father\s*grass|father\s*crop|further\s*grass)\b', 'fodder grass', cleaned, flags=re.IGNORECASE)
        return cleaned

    def _clean_spoken_output(self, text: str) -> str:
        """Cleans internal artifacts, leaked prompt notes, and HTML while preserving bold, bullets, charts, and line breaks."""
        if not text:
            return "Sir, your farm operations are running normally."

        text = _LEAKED_NOTE_RE.sub("", text)

        chart_blocks = []
        def save_chart_block(m):
            b_txt = m.group(0)
            if any(k in b_txt.lower() for k in ["```chart", "```json:chart", "```mermaid"]):
                chart_blocks.append(b_txt)
                return f"__FARM_CHART_PRESERVED_{len(chart_blocks)-1}__"
            return ""

        clean = re.sub(r'```[\s\S]*?```', save_chart_block, text)
        clean = re.sub(r'The function `?\w+`?.*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'to=functions\.[\w_]+', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'assistant\s*commentary[\s\S]*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'</?(?:br|p|b|i|span|div|strong|em|ul|li|ol|table|tr|td|th)[^>]*>', ' ', clean, flags=re.IGNORECASE)

        clean = re.sub(r'\*{3,}', '**', clean)
        clean = clean.replace("`", "").replace("—", "-")
        clean = re.sub(r'[ \t]+', ' ', clean)
        clean = re.sub(r'\n{3,}', '\n\n', clean).strip()

        for idx, blk in enumerate(chart_blocks):
            clean = clean.replace(f"__FARM_CHART_PRESERVED_{idx}__", f"\n\n{blk}\n\n")

        return clean or "Sir, your farm operations are running normally."

    def _sanitize_tool_args(self, tool_spec: Dict[str, Any], args: Any, farm_id: Optional[str] = None) -> Dict[str, Any]:
        """Unpacks parameters and injects farm_id if accepted."""
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}

        if not isinstance(args, dict):
            args = {}

        if "parameters" in args and isinstance(args["parameters"], dict):
            args = args["parameters"]
        elif "arguments" in args and isinstance(args["arguments"], dict):
            args = args["arguments"]

        valid_props = tool_spec.get("parameters", {}).get("properties", {})
        clean = {}

        for k, val in args.items():
            if k in valid_props:
                clean[k] = val

        if "farm_id" in valid_props and not clean.get("farm_id") and farm_id:
            clean["farm_id"] = farm_id

        return clean

    async def process_user_message(
        self,
        user_text: str,
        history: List[Dict[str, str]],
        session_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        detected_language: Optional[str] = None
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Coordinates full LLM cycle: phonetic correction -> first pass with tools ->
        database query execution for user's farm -> second pass synthesis -> formatted output.
        """
        user_text = self.normalize_dairy_phonetics(user_text)

        raw_lang = (detected_language or "").strip().lower()
        if not raw_lang or raw_lang in {"auto", "all", "multilingual", "none", "null"}:
            from ..audio.stt import detect_language_from_text
            raw_lang = detect_language_from_text(user_text)
        lang = _normalize_language(user_text, raw_lang)

        logger.info(f"[AgentRouter] User Input: '{user_text}' | Farm: {farm_id} | Language: '{lang}'")

        if not farm_id or not str(farm_id).strip() or str(farm_id).strip().lower() in {"none", "null", "undefined", "unauthenticated"}:
            env_farm = os.getenv("TARGET_FARM_ID", "").strip()
            farm_id = env_farm if env_farm else None

        if self._is_greeting_or_introduction(user_text):
            logger.info(f"[AgentRouter] User sent greeting: '{user_text}'. Responding with agent introduction.")
            greeting_text = self._generate_greeting_response(user_text)
            if not _matches_target_language(greeting_text, lang):
                greeting_text = self._fallback_tool_summary("greeting", {}, user_text, lang=lang)
            return greeting_text, {"executed": False, "tool": None, "language": lang}

        lower_u = user_text.lower()

        is_security_or_cross_farm_query = any(phrase in lower_u for phrase in [
            "access another farm", "access other farm", "can user access another farm", "can i access another farm",
            "access another user", "access other user", "other user data", "another user data", "other farm",
            "how user can access another farm", "how can user access another farm", "how can i access another farm",
            "view another farm", "see another farm", "view other user", "can user access another",
            "security purpose", "farm security", "data privacy", "how security", "give security", "access another",
            "மற்ற பண்ணை", "அடுத்த பண்ணை", "வேறு பண்ணை", "மற்ற பயனர்"
        ])
        is_user_query = any(phrase in lower_u for phrase in [
            "how many user", "how many users", "users in the application", "users in application",
            "user in the application", "user in application", "total user", "total users",
            "user count", "registered user", "registered users", "who are the users", "who is the user",
            "app user", "app users", "all user", "all users", "list of user", "list of users",
            "பயனர்கள் எத்தனை", "பயனர்கள்", "कितने यूजर", "कितने उपयोगकर्ता"
        ])
        if is_security_or_cross_farm_query or is_user_query:
            logger.info("[SecurityGuard] Enforcing multi-tenant isolation and user data privacy.")
            security_resp = await self._generate_security_privacy_response(user_text, farm_id, lang=lang)
            if not _matches_target_language(security_resp, lang):
                security_resp = self._fallback_tool_summary("farm_security_and_privacy", {}, user_text, lang=lang)
            return security_resp, {"executed": True, "tool": "farm_security_and_privacy", "language": lang}

        status_triggers = [
            "today status", "today's status", "what is today status", "what's today status",
            "what is today's status", "what today status", "today farm status", "status today",
            "yesterday status", "yesterday's status", "what is yesterday status", "what's yesterday status",
            "what is yesterday's status", "what yesterday status", "yesterday farm status", "status yesterday",
            "yesterday status in farm", "today status in farm", "status in farm", "status of farm", "farm status",
            "today summary", "yesterday summary", "what happened today", "what happened yesterday",
            "what happened", "what happned", "what hapned", "happned", "hapned", "happened",
            "stausts", "stiats", "stauts", "what is today stausts", "what is today stiats",
            "what is yesterday stausts", "what is yesterday stiats",
            "farm activity", "farm activities", "yesterday activity", "today activity", "yesterday data", "today data",
            "current farm status", "herd status today", "herd status yesterday", "live status", "today live status",
            "இன்றைய பண்ணை நிலவரம்", "இன்றைய நிலவரம்", "நேற்றைய பண்ணை நிலவரம்", "நேற்றைய நிலவரம்", "பண்ணை நிலவரம்", "நிலவரம்",
            "आज का स्टेटस", "कल का स्टेटस", "आज की स्थिति", "कल की स्थिति", "फार्म स्टेटस"
        ]
        is_yesterday_requested = any(w in lower_u for w in ["yesterday", "yester", "நேற்று", "कल"])
        target_date_requested = "yesterday" if is_yesterday_requested else "today"

        is_camera_status_req = bool(_CAMERA_QUERY_RE.search(user_text)) and not any(
            w in lower_u for w in ["proof", "image", "photo", "pic", "picture", "snapshot", "evidence", "படம்", "ஆதாரம்", "புகைப்படம்", "तस्वीर", "सबूत"]
        )
        is_farm_status = (not is_camera_status_req) and (
            any(phrase in lower_u for phrase in status_triggers)
            or (
                ("status" in lower_u or "stausts" in lower_u or "stiats" in lower_u or "stauts" in lower_u or "happ" in lower_u or "activit" in lower_u)
                and any(w in lower_u for w in ["today", "yesterday", "yester", "farm", "herd", "now", "இன்று", "நேற்று", "பண்ணை"])
            )
        )
        if is_camera_status_req and "get_cameras_status" in FARM_TOOLS and any(
            w in lower_u for w in ["status", "list", "show", "active", "online", "which", "how many", "check", "connected", "all", "நிலை", "स्थिति"]
        ):
            logger.info(f"[FastPath] Camera status query dispatched for '{user_text}'")
            tool_result = await FARM_TOOLS["get_cameras_status"]["function"](farm_id=farm_id)
            direct_summary = self._fallback_tool_summary("get_cameras_status", tool_result, user_text, lang=lang)
            return direct_summary, {
                "executed": True,
                "tool": "get_cameras_status",
                "language": lang,
                "result": tool_result,
                "proof_images": [],
            }
        if is_farm_status:
            logger.info(f"[FastPath] Immediate Ground-Truth Farm Overview dispatched for '{user_text}' with target_date='{target_date_requested}'")
            tool_spec = FARM_TOOLS.get("get_farm_overview")
            if tool_spec:
                tool_result = await tool_spec["function"](farm_id=farm_id, target_date=target_date_requested)
                direct_summary = self._fallback_tool_summary("get_farm_overview", tool_result, user_text, lang=lang)
                ret_proofs = tool_result.get("proof_images", []) if tool_result.get("total_activities_detected", 0) > 0 else []
                return direct_summary, {
                    "executed": True,
                    "tool": "get_farm_overview",
                    "language": lang,
                    "result": tool_result,
                    "proof_images": ret_proofs,
                    "is_status_query": True
                }

        is_image_proof_req = any(w in lower_u for w in ["proof", "image", "photo", "pic", "picture", "snapshot", "evidence", "படம்", "ஆதாரம்", "புகைப்படம்", "तस्वीर", "सबूत"])
        if is_image_proof_req:
            logger.info(f"[FastPath] Immediate CCTV Proof Query dispatched for '{user_text}'")
            req_act = None
            if any(w in lower_u for w in ["mount", "heat", "estrus", "breeding", "சினைப்பருவம்"]):
                req_act = "estrus"
            elif not _is_inventory_query(lower_u) and any(w in lower_u for w in ["feed", "eating", "fodder", "manger", "தீவனம்"]):
                req_act = "feeding"
            elif any(w in lower_u for w in ["sick", "disease", "mastitis", "bcs", "நோய்"]):
                req_act = "disease"

            cow_match = re.search(r'\b(cow\s*\d+|cow\d+|cattle\s*#?\d+)\b', lower_u)
            target_cow = None
            if cow_match:
                raw_cow = cow_match.group(1).replace(" ", "").upper()
                digits = re.findall(r'\d+', raw_cow)
                target_cow = f"COW{int(digits[0]):03d}" if digits else raw_cow

            tool_spec = FARM_TOOLS.get("get_cctv_proof_and_images")
            if tool_spec:
                tool_result = await tool_spec["function"](farm_id=farm_id, cattle_id=target_cow, activity_type=req_act)
                direct_summary = self._fallback_tool_summary("get_cctv_proof_and_images", tool_result, user_text, lang=lang)
                return direct_summary, {
                    "executed": True,
                    "tool": "get_cctv_proof_and_images",
                    "language": lang,
                    "result": tool_result,
                    "proof_images": tool_result.get("proof_images", [])
                }

        low_bcs_intent = bool(_LOW_BCS_OVERRIDE_RE.search(user_text)) and not _extract_cattle_tag(user_text)
        messages = build_agent_messages(history, user_text, language=lang)

        assistant_msg, tool_calls = await llm_client.chat(
            messages=messages,
            tools=OPENAI_TOOLS,
            max_tokens=650,
            temperature=0.2
        )

        content = assistant_msg.get("content", "").strip() if assistant_msg else ""
        is_llm_error = not assistant_msg or not content or "cannot connect" in content.lower() or "error" in content.lower() or "failed" in content.lower() or "offline" in content.lower()

        if tool_calls and len(tool_calls) > 0:
            extracted_tag = _extract_cattle_tag(user_text)
            executed_results: Dict[str, Any] = {}
            all_proof_images: List[Dict[str, Any]] = []
            primary_tool_name: Optional[str] = None
            primary_clean_args: Dict[str, Any] = {}

            for tc in tool_calls:
                function_data = tc.get("function", {})
                t_name = function_data.get("name") or tc.get("name")
                raw_args = function_data.get("arguments") or tc.get("arguments", {})

                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except Exception:
                        raw_args = {}

                logger.info(f"[AgentRouter] LLM Selected Tool: {t_name} with args {raw_args}")

                t_spec = FARM_TOOLS.get(t_name)
                if not t_spec and t_name != "get_recent_bcs_records":
                    continue

                c_args = (
                    self._sanitize_tool_args(t_spec, raw_args, farm_id=farm_id)
                    if t_spec
                    else ({"farm_id": farm_id} if farm_id else {})
                )
                if t_spec and "cattle_id" in t_spec.get("parameters", {}).get("properties", {}) and not c_args.get("cattle_id"):
                    if extracted_tag:
                        c_args["cattle_id"] = extracted_tag

                if t_name == "get_recent_bcs_records" and low_bcs_intent:
                    c_args["low_bcs_only"] = True
                    c_args["max_bcs"] = LOW_BCS_THRESHOLD

                if t_name == "veterinary_and_products_rag" and not c_args.get("query"):
                    c_args["query"] = user_text

                if t_name == "get_warehouse_inventory" and c_args.get("item_query"):
                    normalized_item = _normalize_inventory_item_query(c_args["item_query"])
                    if normalized_item:
                        c_args["item_query"] = normalized_item
                    else:
                        c_args.pop("item_query", None)

                is_today_q = any(w in lower_u for w in ["today", "இன்று", "आज"])
                is_yester_q = any(w in lower_u for w in ["yesterday", "yester", "நேற்று", "कल"])
                if t_name in ["get_farm_overview", "get_estrus_and_heat_alerts", "get_feed_and_nutrition", "get_milk_yield_records"]:
                    if is_today_q and not c_args.get("target_date"):
                        c_args["target_date"] = "today"
                    elif is_yester_q and not c_args.get("target_date"):
                        c_args["target_date"] = "yesterday"

                try:
                    if t_name == "get_recent_bcs_records" and not t_spec:
                        t_res = await get_recent_bcs_records(**c_args)
                    else:
                        t_res = await t_spec["function"](**c_args)
                except Exception as e:
                    logger.warning(f"[AgentRouter] Tool '{t_name}' execution error: {e}. Retrying safely...")
                    try:
                        t_res = await t_spec["function"](farm_id=farm_id) if t_spec else {}
                    except Exception as e3:
                        logger.error(f"[AgentRouter] Tool '{t_name}' failed completely: {e3}")
                        t_res = {
                            "status": "unavailable",
                            "message": f"Real-time sensor data temporarily unavailable for {t_name}.",
                            "proof_images": [],
                        }

                if not isinstance(t_res, dict):
                    t_res = {"data": t_res}

                if t_name == "get_sick_cattle_and_health_warnings" or low_bcs_intent:
                    t_res = _filter_strict_low_bcs_result(t_res)

                executed_results[t_name] = t_res
                if isinstance(t_res.get("proof_images"), list):
                    all_proof_images.extend(t_res["proof_images"])

                if primary_tool_name is None:
                    primary_tool_name = t_name
                    primary_clean_args = c_args

            if executed_results:
                tool_name = primary_tool_name
                clean_args = primary_clean_args
                proof_images = all_proof_images
                tool_result = (
                    next(iter(executed_results.values()))
                    if len(executed_results) == 1
                    else executed_results
                )
                tools_label = ", ".join(executed_results.keys())

                lang_sys_prefix = ""
                if lang in {"ta", "tamil"}:
                    lang_sys_prefix = (
                        "MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in pure TAMIL.\n"
                        "All headings, bullet points, numbers, animal details, and veterinary recommendations MUST BE IN TAMIL.\n"
                        "NEVER output pure English headings like 'Urgent Health Warnings' or 'Veterinary Action Plan'.\n\n"
                    )
                elif lang in {"hi", "hindi"}:
                    lang_sys_prefix = (
                        "MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in pure HINDI.\n"
                        "All headings, bullet points, numbers, animal details, and veterinary recommendations MUST BE IN HINDI.\n"
                        "NEVER output pure English headings like 'Urgent Health Warnings' or 'Veterinary Action Plan'.\n\n"
                    )
                elif lang == "hinglish":
                    lang_sys_prefix = (
                        "MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in conversational HINGLISH (Hindi words written in Latin letters).\n"
                        "NEVER output pure formal English.\n\n"
                    )
                elif lang == "tanglish":
                    lang_sys_prefix = (
                        "MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in friendly TANGLISH (Tamil words in English letters).\n"
                        "NEVER output pure formal English.\n\n"
                    )

                synthesis_messages = [
                    {"role": "system", "content": lang_sys_prefix + SECOND_PASS_SYNTHESIS_PROMPT}
                ]
                for turn in history[-4:]:
                    c = turn.get("content", "")
                    if c and not c.startswith("{"):
                        synthesis_messages.append({"role": turn.get("role", "user"), "content": c})

                now_ist = datetime.datetime.now(IST)
                today_str = now_ist.strftime("%Y-%m-%d")
                yesterday_str = (now_ist - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
                curr_time_str = now_ist.strftime("%A, %d %B %Y, %I:%M %p IST")

                lang_inst = "11. LANGUAGE REQUIREMENT: Respond in clear, helpful English."
                if lang == "tanglish":
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in TANGLISH (Tamil words in English script).\n"
                        "You MUST formulate your response in natural, friendly TANGLISH using English letters (e.g. 'Cow C101-ku inaiku 5 kg green fodder kudunga, milk yield 12 litres irukku, heat alert illa').\n"
                        "NEVER output pure English prose."
                    )
                elif lang in {"ta", "tamil"}:
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in TAMIL. You MUST formulate your response entirely in Tamil script.\n"
                        "Translate all headings into Tamil.\n"
                        "NEVER output pure English prose."
                    )
                elif lang in {"hi", "hindi"}:
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in HINDI. You MUST formulate your response entirely in Hindi (Devanagari script).\n"
                        "Translate all headings into Hindi.\n"
                        "NEVER output pure English prose or mix in Romanized Hinglish."
                    )
                elif lang == "hinglish":
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in HINGLISH (Hindi words in Latin letters).\n"
                        "You MUST formulate your response in conversational HINGLISH using English letters (e.g. 'Cow 1004 ka aaj doodh 12 litres hai, koi heat alert nahi hai').\n"
                        "NEVER output pure formal English or switch to Devanagari script."
                    )

                synthesis_prompt = (
                    f"{lang_sys_prefix}"
                    f"Current Real-Time: {curr_time_str}. Today is {today_str}, yesterday was {yesterday_str}.\n"
                    f"User asked: '{user_text}' (Detected Language: {lang})\n\n"
                    f"Retrieved Farm Vision & Telemetry Data for '{tools_label}':\n"
                    f"{json.dumps(tool_result, default=str, ensure_ascii=False)}\n\n"
                    "FORMATTING & ACCURACY REQUIREMENTS:\n"
                    f"1. STRICT TEMPORAL ACCURACY: If user asked for TODAY, report ONLY today's data ({today_str}). If 0 events, state clearly 0 events. NEVER mix dates.\n"
                    "2. ANSWER ONLY WHAT WAS ASKED: Give a direct, concise answer.\n"
                    "3. MANDATORY BOLD FORMATTING: Wrap ALL headings, cattle IDs, camera IDs, numbers, keywords, dates, and metrics in **double asterisks**.\n"
                    "4. Use clean bullet points (•) with bold key items. NEVER output plain unformatted text.\n"
                    "5. USE MARKDOWN TABLES for structured data (cost breakdowns, comparisons, metrics with multiple columns). Format: | **Header** | **Value** | with separator row |---|---|\n"
                    "6. Keep response concise. No long paragraphs.\n"
                    f"7. ESTRUS CONFIDENCE THRESHOLD: Only report estrus detections with >{ESTRUS_CONFIDENCE_THRESHOLD * 100:.0f}% confidence.\n"
                    f"8. {'Mention that CCTV capture proof images are displayed below in your chat gallery.' if proof_images else ''}\n"
                    "9. GROUND TRUTH: ONLY report what exists in the retrieved database data. Never invent or hallucinate data.\n"
                    "10. CHIMERTECH PRODUCT INTEGRATION: If the question is about estrus, mounting, breeding, or artificial insemination, mention that Chimertech has the **Chimertech Visual AI Insemination Gun with HD Camera** and **Chimertech Estrus Detection Kit** available on **chimertech.shop**. If about mastitis, mention **Chimertech Quadmastest** and **CMT Kit**.\n"
                    f"{lang_inst}"
                )
                synthesis_messages.append({"role": "user", "content": synthesis_prompt})

                second_msg, _ = await llm_client.chat(
                    messages=synthesis_messages,
                    tools=None,
                    max_tokens=850,
                    temperature=0.3
                )

                synth_content = second_msg.get("content", "").strip() if second_msg else ""
                if synth_content and "cannot connect" not in synth_content.lower() and "error" not in synth_content.lower() and "offline" not in synth_content.lower():
                    final_answer = self._clean_spoken_output(synth_content)
                    if not _matches_target_language(final_answer, lang):
                        final_answer = self._fallback_tool_summary(tool_name, executed_results[tool_name], user_text, lang=lang)
                    return final_answer, {
                        "executed": True,
                        "tool": tool_name,
                        "tools_called": list(executed_results.keys()),
                        "language": lang,
                        "arguments": clean_args,
                        "result": tool_result,
                        "proof_images": proof_images
                    }

                direct_summary = self._fallback_tool_summary(tool_name, executed_results[tool_name], user_text, lang=lang)
                return direct_summary, {
                    "executed": True,
                    "tool": tool_name,
                    "tools_called": list(executed_results.keys()),
                    "language": lang,
                    "arguments": clean_args,
                    "result": tool_result,
                    "proof_images": proof_images
                }

        if not is_llm_error and content:
            final_clean = self._clean_spoken_output(content)
            if not _matches_target_language(final_clean, lang):
                final_clean = self._fallback_tool_summary("greeting", {}, user_text, lang=lang)
            return final_clean, {"executed": False, "tool": None, "language": lang}

        logger.warning(
            "[AgentRouter] Falling back deterministically (is_llm_error=%s, content_preview=%r)",
            is_llm_error,
            (content or "")[:120],
        )
        return await self._execute_offline_fallback(user_text, history, farm_id=farm_id, lang=lang)

    def _is_greeting_or_introduction(self, user_text: str) -> bool:
        """Determines if the message is purely a greeting or asking for identity."""
        lower_u = user_text.lower().strip()
        cleaned = re.sub(r'[^\w\s\u0900-\u0D7F]', '', lower_u).strip()
        words = cleaned.split()

        if any(ch.isdigit() for ch in cleaned) or len(words) > 4:
            return False

        ACTION_WORDS = {
            "proof", "image", "photo", "pic", "camera", "cctv", "estrus", "heat",
            "feed", "manger", "cow", "cow001", "cow002", "cow003", "cattle",
            "mastitis", "cmt", "status", "summary", "report", "telemetry", "details",
            "worker", "workers", "milk", "yield", "count", "yesterday", "today",
            "cost", "money", "spend", "plan", "build", "user", "users", "application",
            "app", "fever", "symptom", "symptoms", "sysmptom", "sysmptoms", "gir",
            "litre", "litres", "liter", "liters", "increase", "boost", "how", "why",
            "warehouse", "stock", "stok", "inventory", "bacha", "godown",
            "compliance", "audit", "welfare", "breeding", "calving", "calve",
            "bcs", "melinja",
            "நோய்", "பால்", "மாடு", "மாடுகள்", "பயனர்", "பயனர்கள்", "காய்ச்சல்", "அறிகுறி", "உற்பத்தி"
        }
        if any(w in ACTION_WORDS for w in words):
            return False

        cleaned_no_names = cleaned
        for name in ["ragul", "sir", "there", "bro", "pashux", "ராகுல்", "ஐயா", "சார்", "राहुल", "सर", "जी"]:
            cleaned_no_names = re.sub(rf'\b{name}\b' if name.isascii() else rf'(?<!\S){name}(?!\S)', '', cleaned_no_names).strip()

        NATIVE_GREETINGS = {
            "வணக்கம்", "வணக்கங்கள்", "ஹலோ", "ஹாய்", "வந்தனம்",
            "नमस्ते", "नमस्कार", "प्रणाम", "हेलो", "हाय", "राम राम", "जय श्री कृष्णा",
            "hello", "hi", "hii", "hiii", "hey", "heyy", "namaste", "vanakkam", "namaskar"
        }
        if cleaned_no_names in NATIVE_GREETINGS or any(w in NATIVE_GREETINGS for w in words):
            return True

        GREETING_REGEX = r'^(h+[eaiouy]+[iyl]*|hello+|hallo+|namaste+|vanakkam+|yo+|hola+|howdy+|good\s*(morning|afternoon|evening|day)|greetings)$'
        if re.match(GREETING_REGEX, cleaned_no_names):
            return True

        GREETING_PHRASES = {
            "who are you", "what is your name", "introduce yourself",
            "tell me about yourself", "what can you do", "help me",
            "how are you", "epdi irukinga", "kaise ho", "kya haal hai",
            "யார் நீ", "உன்னால் என்ன செய்ய முடியும்", "எப்படி இருக்கீங்க", "எப்படி இருக்கிறீர்கள்",
            "तुम कौन हो", "आप कैसे हैं", "क्या हाल है"
        }
        if any(p in lower_u for p in GREETING_PHRASES):
            return True

        if len(words) <= 3 and any(re.match(GREETING_REGEX, re.sub(r'([a-z])\1+', r'\1', w)) for w in words):
            return True

        return False

    def _generate_greeting_response(self, user_text: str) -> str:
        """Friendly, conversational AI agent response."""
        is_tamil = any(ord(char) >= 0x0B80 and ord(char) <= 0x0BFF for char in user_text)
        is_hindi = any(ord(char) >= 0x0900 and ord(char) <= 0x097F for char in user_text)
        lower_u = user_text.lower().strip()
        is_tanglish = any(w in lower_u for w in ["vanakkam", "epdi", "eppadi", "irukinga", "sollunga", "enna", "paal", "maadu", "kudunga", "pannunga", "nalla", "inaiku", "inniku"])
        is_intro_query = any(phrase in lower_u for phrase in [
            "who are you", "what is your name", "what can you do", "introduce yourself",
            "tell me about yourself", "help me", "யார் நீ", "உன்னால் என்ன செய்ய முடியும்", "तुम कौन हो", "yar neenga", "neenga yar"
        ])

        if is_tanglish:
            if not is_intro_query:
                return "Vanakkam! Naan **RAGUL**. Inaiku unga farm or cows pathi enna status check pannanum?"
            return (
                "Vanakkam! Naan **RAGUL**, ungal PashuX AI Dairy Farm Supervisor.\n\n"
                "Inaiku ungaluku eppadi help pannanum?\n"
                "• Cow status paaka (e.g. **COW001**, **COW002**, **1004**)\n"
                "• Estrus / Heat alerts & AI timing check panna\n"
                "• Live CCTV camera proof photos paaka\n"
                "• Manger feed & fodder logs check panna\n"
                "• Mastitis testing & veterinary advice\n\n"
                "Enna check pannanum sollunga?"
            )

        if is_tamil:
            if not is_intro_query:
                return "வணக்கம் ஐயா! நான் **ராகுல் (RAGUL)**. இன்று உங்கள் பால் பண்ணை அல்லது மாடுகள் பற்றி என்ன நிலவரம் பார்க்க வேண்டும், ஐயா?"
            return (
                "வணக்கம் ஐயா! நான் **ராகுல் (RAGUL)**, உங்கள் PashuX AI பால் பண்ணை மேற்பார்வையாளர்.\n\n"
                "இன்று உங்களுக்கு எவ்வாறு உதவ வேண்டும், ஐயா?\n"
                "• குறிப்பிட்ட மாட்டைக் கண்காணிக்க (எ.கா. **COW001**, **COW002**)\n"
                "• சினைப்பருவ மத எச்சரிக்கைகள் & சினை ஊசி நேரம்\n"
                "• நேரடி சிசிடிவி புகைப்பட ஆதாரங்களைப் பார்க்க\n"
                "• தொழுவ தீவன நிகழ்வுகள் மற்றும் நேரம்\n"
                "• மடிநோய் பரிசோதனை & சிகிச்சை வழிகாட்டுதல்\n\n"
                "என்ன பார்க்க விரும்புகிறீர்கள், ஐயா?"
            )

        if is_hindi:
            if not is_intro_query:
                return "नमस्ते सर! मैं **राहुल (RAGUL)** हूँ। आज आपके डेयरी फार्म या पशुओं के बारे में क्या जानना चाहते हैं, सर?"
            return (
                "नमस्ते सर! मैं **राहुल (RAGUL)**, आपका PashuX AI डेयरी फार्म सुपरवाइज़र।\n\n"
                "आज मैं आपकी और आपके डेयरी फार्म की क्या सहायता कर सकता हूँ, सर?\n"
                "• गाय की स्थिति जांचें (जैसे **COW001**, **COW002**)\n"
                "• मद / हीट अलर्ट और गर्भाधान का समय\n"
                "• CCTV कैमरा डिटेक्शन तस्वीरें\n"
                "• चारा और फीडिंग लॉग\n"
                "• थनैला जांच और पशु चिकित्सा सलाह\n\n"
                "आज आप क्या जानना चाहते हैं, सर?"
            )

        if not is_intro_query:
            return "Hello Sir! I am **RAGUL**, your PashuX AI Dairy Farm Supervisor. How can I help you and your herd today, Sir?"

        return (
            "Hello Sir! I am **RAGUL**, your PashuX AI Dairy Farm Supervisor.\n\n"
            "How can I help you and your herd today, Sir? You can ask me to:\n"
            "• Check specific cows (e.g. **COW001**, **COW002**, **1004**)\n"
            "• Detect **estrus (heat)** & AI insemination window\n"
            "• View **CCTV detection proof photos**\n"
            "• Inspect **manger feeding logs**\n"
            "• Veterinary advice & **mastitis screening**\n\n"
            "What would you like to check, Sir?"
        )

    async def _generate_security_privacy_response(self, user_text: str, farm_id: Optional[str] = None, lang: Optional[str] = None) -> str:
        """
        Enforces strict multi-tenant data privacy and security.
        """
        is_tamil = any(ord(char) >= 0x0B80 and ord(char) <= 0x0BFF for char in user_text)
        eff_lang = _normalize_language(user_text, lang)
        f_id = farm_id or "authorized_farm"

        try:
            user_row = await supabase_db.fetch_one(
                "SELECT name AS full_name, phone_number FROM public.users WHERE id IN (SELECT user_id FROM public.farms WHERE id::text = $1) LIMIT 1",
                str(f_id),
            )
        except Exception:
            user_row = None

        user_name = user_row.get("full_name", "Authorized Farm Owner") if user_row else "Authorized Farm Owner"
        user_role = "Owner"

        if is_tamil:
            return (
                f"வணக்கம் ஐயா! பண்ணைத் தரவு பாதுகாப்பு மற்றும் பல பயனர் தனிமைப்படுத்தல் (Multi-Tenant Data Security) விதிமுறைகள் இதோ:\n\n"
                f"1. **பண்ணைத் தரவு பாதுகாப்பு மற்றும் ரகசியத்தன்மை:**\n"
                f"• **நீங்கள் உங்கள் சொந்தப் பண்ணையின் தரவுகளை மட்டுமே பார்க்கவும் நிர்வகிக்கவும் முடியும்.**\n"
                f"• **ஒரு பயனர் மற்றொரு பண்ணையின் தரவையோ அல்லது பிற பயனர்களின் தகவல்களையோ அணுகுவது பாதுகாப்பு காரணங்களுக்காக முற்றிலுமாகத் தடுக்கப்பட்டுள்ளது.**\n"
                f"• பிற பயனர்களின் எண்ணிக்கை, பண்ணைப் பெயர், அல்லது விவரங்களை இந்த பயன்பாட்டில் பார்க்க முடியாது.\n\n"
                f"2. **உங்கள் அங்கீகரிக்கப்பட்ட கணக்கு விவரங்கள்:**\n"
                f"• **அங்கீகரிக்கப்பட்ட பயனர்:** **{user_name}** (பதவி: **{user_role}**)\n"
                f"• **ஒதுக்கப்பட்ட பண்ணை:** Target Farm ID: `{f_id}`\n\n"
                f"உங்கள் பண்ணை விவரங்கள் பாதுகாப்பாகவும் ரகசியமாகவும் பராமரிக்கப்படுகின்றன, ஐயா."
            )

        resp = (
            f"Sir, as per the multi-tenant security architecture of the PashuX Farm Management System:\n\n"
            f"1. **Data Privacy & Isolation:**\n"
            f"• **You can only view and manage data belonging to your own farm.**\n"
            f"• **Users cannot access, view, or query data belonging to other farms or other users.** For security reasons, inquiries regarding other users or general user counts are restricted.\n"
            f"• All database operations are strictly scoped to your authorized `farm_id` via secure Row-Level Security (RLS).\n\n"
            f"2. **Your Authorized Account Details:**\n"
            f"• **Authorized User:** **{user_name}** (Role: **{user_role}**)\n"
            f"• **Assigned Farm ID:** `{f_id}`\n\n"
            f"Rest assured, Sir, all your dairy records and camera detections remain private and protected."
        )
        if not _matches_target_language(resp, eff_lang):
            return self._fallback_tool_summary("farm_security_and_privacy", {}, user_text, lang=eff_lang)
        return resp

    def _fallback_tool_summary(self, tool_name: str, data: Dict[str, Any], user_query: str, lang: Optional[str] = None) -> str:
        """Lightweight structured bullet-point fallback formatter supporting EN, TA, Tanglish, HI, and Hinglish."""
        eff_lang = _normalize_language(user_query, lang)
        is_tamil = eff_lang == "ta"
        is_hindi = eff_lang == "hi"
        is_hinglish = eff_lang == "hinglish"
        is_tanglish = eff_lang == "tanglish"

        if tool_name == "greeting":
            if is_tamil:
                return "வணக்கம் ஐயா! நான் **ராகுல் (RAGUL)**, உங்கள் PashuX AI பண்ணை உதவியாளர். இன்று என்ன உதவி தேவை?"
            if is_hindi:
                return "नमस्ते सर! मैं **राहुल (RAGUL)** हूँ, आपका PashuX AI डेयरी फार्म सहायक। आज क्या मदद चाहिए?"
            if is_hinglish:
                return "Namaste Sir! Main **RAGUL** hoon, aapka PashuX AI Dairy Farm Supervisor. Aaj kya help chahiye?"
            if is_tanglish:
                return "Vanakkam Sir! Naan **RAGUL**, unga PashuX AI Farm Supervisor. Inaiku enna help venum sollunga?"
            return "Hello Sir! I am **RAGUL**, your PashuX AI Dairy Farm Supervisor. How can I assist you today?"

        if tool_name == "get_recent_bcs_records":
            recs = data.get("recent_bcs_records") or []
            if not recs:
                if is_tamil:
                    return "ஐயா, தரவுத்தளத்தில் சமீபத்திய BCS பதிவுகள் எதுவும் கிடைக்கவில்லை."
                if is_hindi:
                    return "सर, डेटाबेस में हाल के कोई BCS रिकॉर्ड नहीं मिले।"
                if is_hinglish:
                    return "Sir, database mein koi recent BCS record nahi mila."
                if is_tanglish:
                    return "Database-la recent BCS records edhuvum kidaikkala."
                return "Sir, no recent BCS records were found in the database."
            if is_tamil:
                head = "ஐயா, சமீபத்திய BCS பதிவுகள்:\n\n"
            elif is_hindi:
                head = "सर, हाल के BCS रिकॉर्ड:\n\n"
            elif is_hinglish:
                head = "Sir, recent BCS records:\n\n"
            elif is_tanglish:
                head = "Sir, unga recent BCS records:\n\n"
            else:
                head = "Sir, here are the recent BCS records:\n\n"
            lines = [
                f"• **{item.get('cattle_id')}**: BCS **{item.get('bcs_score')} / 5.0** (Recorded: **{item.get('recorded_at') or 'N/A'}**)"
                for item in recs
            ]
            return head + "\n".join(lines)

        if tool_name == "get_compliance_audit_report":
            return data.get("summary") or "Compliance audit completed."

        if tool_name == "get_warehouse_inventory":
            inv = data.get("inventory", [])
            if not inv:
                if is_tamil:
                    return "ஐயா, கிடங்கு இருப்பில் தற்போது **0 பதிவு செய்யப்பட்ட பொருட்கள்** உள்ளன."
                if is_hindi:
                    return "सर, गोदाम स्टॉक में अभी **0 दर्ज आइटम** हैं।"
                if is_hinglish:
                    return "Sir, aaj godown stock mein **0 items** hain."
                if is_tanglish:
                    return "Sir, warehouse inventory-la ippo **0 recorded stock items** thaan irukku."
                return "Sir, warehouse inventory currently has **0 recorded stock items** in the farm database."
            if is_tamil:
                head = "ஐயா, கிடங்கு தீவன இருப்பு விவரம்:\n\n"
            elif is_hindi:
                head = "सर, गोदाम फीड स्टॉक विवरण:\n\n"
            elif is_hinglish:
                head = "Sir, godown mein aaj feed stock details hain:\n\n"
            elif is_tanglish:
                head = "Sir, unga godown-la theevanam stock details irukku:\n\n"
            else:
                head = "Sir, here is the current warehouse feed inventory:\n\n"
            lines = [
                f"• **{item.get('item_name', 'Feed Item')}**: **{item.get('quantity', 0)} {item.get('unit', 'kg')}**"
                for item in inv
            ]
            return head + "\n".join(lines)

        if tool_name == "get_milk_yield_records":
            recs = data.get("records", [])
            if not recs:
                cid = data.get("cattle_id", "")
                if is_tamil:
                    return f"ஐயா, **மாடு {cid}**-க்கு பால் மகசூல் பதிவுகள் எதுவும் கிடைக்கவில்லை."
                if is_hindi:
                    return f"सर, **गाय {cid}** का कोई दूध रिकॉर्ड नहीं मिला।"
                if is_hinglish:
                    return f"Sir, **Cow {cid}** ka aaj koi doodh record nahi mila hai."
                if is_tanglish:
                    return f"Sir, **Cow {cid}**-ku paal record edhuvum illa."
                return f"Sir, no milk yield records found for **Cow {cid}**."
            r = recs[0]
            yield_val = r.get("milk_yield") if r.get("milk_yield") is not None else r.get("yield_litres")
            unit_val = r.get("unit") or "Litres"
            raw_session = r.get("milking_session") or r.get("session")
            session_val = str(raw_session).strip() if raw_session is not None and str(raw_session).strip() else ""
            session_line_ta = f"\n• **நேரம்:** **{session_val} session**" if session_val else ""
            session_line_hi = f"\n• **सत्र:** **{session_val} session**" if session_val else ""
            session_line_en = f"\n• **Session:** **{session_val} session**" if session_val else ""
            if is_tamil:
                return (
                    f"ஐயா, **மாடு {r.get('cattle_id')}** பால் மகசூல் பதிவு (**{r.get('record_date')}**):\n\n"
                    f"• **பால் அளவு:** **{yield_val} {unit_val}**{session_line_ta}"
                )
            if is_hindi:
                return (
                    f"सर, **गाय {r.get('cattle_id')}** का दूध रिकॉर्ड (**{r.get('record_date')}**):\n\n"
                    f"• **दूध उत्पादन:** **{yield_val} {unit_val}**{session_line_hi}"
                )
            if is_hinglish:
                return (
                    f"Sir, **Cow {r.get('cattle_id')}** ka milk record (**{r.get('record_date')}**):\n\n"
                    f"• **Milk Yield:** **{yield_val} {unit_val}**{session_line_en}"
                )
            if is_tanglish:
                return (
                    f"Sir, **Cow {r.get('cattle_id')}** oda milk yield (**{r.get('record_date')}**):\n\n"
                    f"• **Milk Yield:** **{yield_val} {unit_val}**{session_line_en}"
                )
            return (
                f"Sir, milk yield record for **{r.get('cattle_id')}** (**{r.get('record_date')}**):\n\n"
                f"• **Milk Yield:** **{yield_val} {unit_val}**{session_line_en}"
            )

        if tool_name == "get_breeding_and_calving_records":
            b_recs = data.get("breeding_records", [])
            c_recs = data.get("calving_records", [])
            h_recs = data.get("heat_records", [])
            pre_recs = data.get("pre_calving_records", [])
            post_recs = data.get("post_calving_records", [])
            if b_recs:
                b = b_recs[0]
                b_method = b.get("breeding_method") or b.get("method") or "AI"
                b_notes = f" ({b.get('notes')})" if b.get("notes") else ""
                if is_tamil:
                    return (
                        f"ஐயா, **மாடு {b.get('cattle_id')}** கடைசி சினைப்பருவ பதிவு **{b.get('breeding_date')}** அன்று "
                        f"**{b_method}**{b_notes} மூலம் பதிவாகியுள்ளது."
                    )
                if is_hindi:
                    return (
                        f"सर, **गाय {b.get('cattle_id')}** का अंतिम ब्रीडिंग रिकॉर्ड **{b.get('breeding_date')}** को "
                        f"**{b_method}**{b_notes} के साथ दर्ज है।"
                    )
                if is_hinglish:
                    return (
                        f"Sir, **Cow {b.get('cattle_id')}** ki last breeding **{b.get('breeding_date')}** ko "
                        f"**{b_method}**{b_notes} se hui thi."
                    )
                if is_tanglish:
                    return (
                        f"Sir, **{b.get('cattle_id')}** oda kadaisi breeding **{b.get('breeding_date')}** anru "
                        f"**{b_method}**{b_notes} moolam nadandhuchu."
                    )
                return (
                    f"Sir, **{b.get('cattle_id')}** was last bred on **{b.get('breeding_date')}** "
                    f"via **{b_method}**{b_notes}."
                )
            if c_recs:
                c = c_recs[0]
                c_date = c.get("actual_calving_date") or c.get("expected_calving_date") or c.get("calving_date")
                c_status = c.get("calving_status") or c.get("status") or "Recorded"
                if is_tamil:
                    return (
                        f"ஐயா, **மாடு {c.get('cattle_id')}** கடைசி கன்று ஈன்ற தேதி **{c_date}**.\n\n"
                        f"• **நிலை:** **{c_status}**"
                    )
                if is_hindi:
                    return (
                        f"सर, **गाय {c.get('cattle_id')}** की अंतिम ब्यात तिथि **{c_date}** है।\n\n"
                        f"• **स्थिति:** **{c_status}**"
                    )
                if is_hinglish:
                    return (
                        f"Sir, **gaay {c.get('cattle_id')}** ki last calving **{c_date}** ko hui hai.\n\n"
                        f"• **Status:** **{c_status}**"
                    )
                if is_tanglish:
                    return (
                        f"Sir, **{c.get('cattle_id')}** maadu oda kadaisi calving **{c_date}**.\n\n"
                        f"• **Status:** **{c_status}** irukku."
                    )
                return (
                    f"Sir, **{c.get('cattle_id')}** calving date: **{c_date}**.\n\n"
                    f"• **Status:** **{c_status}**"
                )
            if h_recs or pre_recs or post_recs:
                sections: List[str] = []
                if h_recs:
                    h = h_recs[0]
                    sections.append(
                        f"• **Heat Records:** **{len(h_recs)}** (latest: Cow **{h.get('cattle_tag_no') or h.get('cattle_id')}** on **{h.get('detection_date')}**)"
                    )
                if pre_recs:
                    pr = pre_recs[0]
                    sections.append(
                        f"• **Pre-Calving Records:** **{len(pre_recs)}** (latest: Cow **{pr.get('cattle_tag_no') or pr.get('cattle_id')}** on **{pr.get('date')}**)"
                    )
                if post_recs:
                    po = post_recs[0]
                    sections.append(
                        f"• **Post-Calving Records:** **{len(post_recs)}** (latest: Cow **{po.get('cattle_tag_no') or po.get('cattle_id')}** on **{po.get('record_date')}**)"
                    )
                return "Here are the recorded reproduction entries for your farm:\n\n" + "\n".join(sections)
            cid = data.get("cattle_id") or ""
            target_label = f" for **Cow {cid}**" if cid else " for your farm"
            if is_tamil:
                return f"ஐயா, சினைப்பருவ அல்லது கன்று ஈன்ற பதிவுகள் எதுவும் கிடைக்கவில்லை."
            if is_hindi:
                return f"सर, कोई ब्रीडिंग या ब्याने का रिकॉर्ड नहीं मिला।"
            if is_hinglish:
                return f"Sir, koi breeding ya calving record nahi mila hai."
            if is_tanglish:
                return f"Sir, breeding/calving record edhuvum illa."
            return f"No breeding, heat, or calving records were found{target_label}."

        if tool_name == "get_mastitis_records":
            tests = data.get("tests") or []
            cid = data.get("cattle_id")
            scope = f" for **Cow {cid}**" if cid else " for your farm"
            if not tests:
                if is_tamil:
                    return "ஐயா, மடிநோய் பரிசோதனை பதிவுகள் எதுவும் இல்லை."
                if is_hindi:
                    return "सर, थनैला जांच का कोई रिकॉर्ड नहीं मिला।"
                if is_hinglish:
                    return "Sir, mastitis test ka koi record nahi mila hai."
                if is_tanglish:
                    return "Sir, mastitis test record edhuvum illa."
                return f"No mastitis test records were found{scope}."
            lines = []
            for t in tests[:10]:
                tag = t.get("cattle_tag_no") or t.get("cattle_id")
                t_date = t.get("test_date") or "N/A"
                t_res = t.get("overall_result") or t.get("test_method") or "Recorded"
                quarters = t.get("quarters") or []
                q_str = ", ".join(
                    f"{q.get('quarter')}: {q.get('result')}"
                    for q in quarters
                    if q.get("quarter")
                )
                lines.append(
                    f"• **Cow {tag}** (**{t_date}**): **{t_res}**"
                    + (f" — Quarters: {q_str}" if q_str else "")
                )
            return f"**Mastitis Test Records{scope} ({len(tests)}):**\n\n" + "\n".join(lines)

        if tool_name == "get_medication_records":
            recs = data.get("records") or []
            cid = data.get("cattle_id")
            scope = f" for **Cow {cid}**" if cid else " for your farm"
            if not recs:
                if is_tamil:
                    return "ஐயா, மருந்து அல்லது சிகிச்சை பதிவுகள் எதுவும் இல்லை."
                if is_hindi:
                    return "सर, दवा या उपचार का कोई रिकॉर्ड नहीं मिला।"
                if is_hinglish:
                    return "Sir, medication ya treatment ka koi record nahi mila hai."
                if is_tanglish:
                    return "Sir, medication record edhuvum illa."
                return f"No medication records were found{scope}."
            lines = []
            for r in recs[:10]:
                tag = r.get("cattle_tag_no") or r.get("cattle_id")
                med = r.get("medication_name") or "Medication"
                s_date = r.get("start_date") or "N/A"
                dosage = f", {r.get('dosage')}" if r.get("dosage") else ""
                lines.append(f"• **Cow {tag}**: **{med}**{dosage} (Start: **{s_date}**)")
            return f"**Medication Records{scope} ({len(recs)}):**\n\n" + "\n".join(lines)

        if tool_name == "get_vaccination_records":
            recs = data.get("records") or []
            cid = data.get("cattle_id")
            scope = f" for **Cow {cid}**" if cid else " for your farm"
            if not recs:
                if is_tamil:
                    return "ஐயா, தடுப்பூசி பதிவுகள் எதுவும் இல்லை."
                if is_hindi:
                    return "सर, टीकाकरण का कोई रिकॉर्ड नहीं मिला।"
                if is_hinglish:
                    return "Sir, vaccination ka koi record nahi mila hai."
                if is_tanglish:
                    return "Sir, vaccination record edhuvum illa."
                return f"No vaccination records were found{scope}."
            lines = []
            for r in recs[:15]:
                tag = r.get("cattle_tag_no") or r.get("cattle_id")
                vtype = r.get("vaccine_type") or f"Vaccine #{r.get('vaccination_id')}"
                lines.append(f"• **Cow {tag}**: **{vtype}**")
            return f"**Vaccination Records{scope} ({len(recs)}):**\n\n" + "\n".join(lines)

        if tool_name == "get_pregnancy_stage_records":
            checks = data.get("pregnancy_checks") or []
            monitoring = data.get("pregnancy_monitoring") or []
            stages = data.get("breeding_stages") or []
            cid = data.get("cattle_id")
            scope = f" for **Cow {cid}**" if cid else " for your farm"
            if not checks and not monitoring:
                stage_note = ""
                if stages:
                    stage_names = ", ".join(str(s.get("stage")) for s in stages if s.get("stage"))
                    if stage_names:
                        stage_note = f"\n\n• **Reference Breeding Stages:** {stage_names}"
                if is_tamil:
                    return f"ஐயா, கர்ப்பப் பரிசோதனை அல்லது கண்காணிப்பு பதிவுகள் எதுவும் இல்லை.{stage_note}"
                if is_hindi:
                    return f"सर, गर्भ जांच या निगरानी का कोई रिकॉर्ड नहीं मिला।{stage_note}"
                if is_hinglish:
                    return f"Sir, pregnancy check ya monitoring ka koi record nahi mila hai.{stage_note}"
                if is_tanglish:
                    return f"Sir, pregnancy check/monitoring record edhuvum illa.{stage_note}"
                return f"No pregnancy check or monitoring records were found{scope}.{stage_note}"
            lines = []
            for pc in checks[:10]:
                tag = pc.get("cattle_tag_no") or pc.get("cattle_id")
                lines.append(
                    f"• **Check — Cow {tag}** (**{pc.get('check_date') or 'N/A'}**): **{pc.get('result') or 'Recorded'}**"
                )
            for pm in monitoring[:10]:
                tag = pm.get("cattle_tag_no") or pm.get("cattle_id")
                lines.append(
                    f"• **Monitoring — Cow {tag}** (**{pm.get('monitoring_date') or 'N/A'}**): **{pm.get('pregnancy_stage') or 'Recorded'}**"
                )
            return f"**Pregnancy Records{scope}:**\n\n" + "\n".join(lines)

        if tool_name == "get_cameras_status":
            cams = data.get("cameras") or []
            if not cams:
                if is_tamil:
                    return "ஐயா, உங்கள் பண்ணையில் பதிவு செய்யப்பட்ட கேமராக்கள் எதுவும் இல்லை."
                if is_hindi:
                    return "सर, आपके फार्म में कोई पंजीकृत कैमरा नहीं मिला।"
                if is_hinglish:
                    return "Sir, aapke farm mein koi registered camera nahi mila."
                if is_tanglish:
                    return "Sir, unga farm-la registered cameras edhuvum illa."
                return "No cameras are registered for your farm."
            lines = []
            for c in cams[:15]:
                cname = c.get("name") or f"Camera {c.get('camera_id')}"
                loc = c.get("shed_location") or c.get("location") or "Unspecified shed"
                dev = f" (Device: **{c.get('device_id')}**)" if c.get("device_id") else ""
                lines.append(f"• **{cname}** — **{loc}**{dev}")
            return f"**Registered CCTV Cameras ({len(cams)}):**\n\n" + "\n".join(lines)

        if tool_name == "get_cattle_profile":
            if not data.get("found"):
                if is_tamil:
                    return "ஐயா, தரவுத்தளத்தில் இந்த மாட்டின் விவரம் கிடைக்கவில்லை."
                if is_hindi:
                    return "सर, डेटाबेस में इस गाय का प्रोफ़ाइल नहीं मिला।"
                if is_hinglish:
                    return "Sir, database mein is gaay ka profile nahi mila hai."
                if is_tanglish:
                    return "Sir, database-la indha maadu profile kidaikkala, illa."
                return data.get("message", "Sir, cattle profile not found in database.")

            cid = data.get("cattle_id", "Cow")
            breed = data.get("breed", "Cattle")
            status = data.get("disease_status", "Healthy")
            bcs = data.get("bcs_score")
            bcs_str = f"**{bcs} / 5.0**" if bcs is not None else "**Not recorded**"
            wt = data.get("estimated_weight_kg")
            wt_str = f"**{wt} kg**" if wt is not None else "**Not recorded**"
            last_seen = data.get("last_seen", "N/A")

            if is_tamil:
                return (
                    f"ஐயா, **{cid}** மாட்டின் விவரம் மற்றும் BCS அறிக்கை:\n\n"
                    f"**மாடு விவரம்:**\n"
                    f"• **மாடு ID:** **{cid}**\n"
                    f"• **இனம்:** **{breed}**\n"
                    f"• **உடல்நிலை:** **{status}**\n"
                    f"• **BCS மதிப்பெண்:** {bcs_str}\n"
                    f"• **மதிப்பிடப்பட்ட எடை:** {wt_str}\n"
                    f"• **கடைசியாகப் பார்த்த நேரம்:** **{last_seen}**"
                )
            if is_hindi:
                return (
                    f"सर, **{cid}** गाय का प्रोफ़ाइल और BCS रिपोर्ट:\n\n"
                    f"**गाय विवरण:**\n"
                    f"• **गाय ID:** **{cid}**\n"
                    f"• **नस्ल:** **{breed}**\n"
                    f"• **स्वास्थ्य स्थिति:** **{status}**\n"
                    f"• **BCS स्कोर:** {bcs_str}\n"
                    f"• **अनुमानित वजन:** {wt_str}\n"
                    f"• **अंतिम अवलोकन:** **{last_seen}**"
                )
            if is_hinglish:
                return (
                    f"Sir, **{cid}** cow ka profile aur BCS report:\n\n"
                    f"**Cattle Profile:**\n"
                    f"• **Cattle ID:** **{cid}**\n"
                    f"• **Breed:** **{breed}**\n"
                    f"• **Health Status:** **{status}**\n"
                    f"• **BCS Score:** {bcs_str}\n"
                    f"• **Estimated Weight:** {wt_str}\n"
                    f"• **Last Seen:** **{last_seen}**"
                )
            if is_tanglish:
                return (
                    f"Sir, **{cid}** maadu oda profile matrum BCS report:\n\n"
                    f"**Maadu Details:**\n"
                    f"• **Cattle ID:** **{cid}**\n"
                    f"• **Breed:** **{breed}**\n"
                    f"• **Health Status:** **{status}**\n"
                    f"• **BCS Score:** {bcs_str}\n"
                    f"• **Estimated Weight:** {wt_str}\n"
                    f"• **Last Seen:** **{last_seen}**"
                )

            return (
                f"Sir, here is the profile and BCS report for **{cid}**:\n\n"
                f"**Cattle Biometrics & Health Profile:**\n"
                f"• **Cattle ID:** **{cid}**\n"
                f"• **Breed:** **{breed}**\n"
                f"• **Health Status:** **{status}**\n"
                f"• **Body Condition Score (BCS):** {bcs_str}\n"
                f"• **Estimated Weight:** {wt_str}\n"
                f"• **Last Assessed:** **{last_seen}**"
            )

        elif tool_name == "get_sick_cattle_and_health_warnings":
            threshold_str = f"{LOW_BCS_THRESHOLD:g}"
            filtered_data = _filter_strict_low_bcs_result(data)
            sick = [
                s for s in (filtered_data.get("sick_cattle") or [])
                if s.get("bcs_score") is None or float(s["bcs_score"]) < LOW_BCS_THRESHOLD
            ]
            action = filtered_data.get("recommended_action", "Isolate flagged animals.")
            if sick:
                items = []
                for s in sick:
                    cid = s.get("cattle_id")
                    name = s.get("name")
                    name_str = f" ({name})" if name and name != f"Cow #{cid}" else ""
                    items.append(
                        f"• **Cow #{cid}**{name_str}: **{s.get('disease_status')}** (BCS: **{s.get('bcs_score')}/5.0**, Weight: **{s.get('estimated_weight_kg')} kg**)\n"
                        f"  - *Warning:* Low Body Condition (BCS {s.get('bcs_score')}/5.0)\n"
                        f"  - *Last Seen:* **{s.get('last_seen')}**"
                    )
                if is_tamil:
                    return (
                        f"**குறைந்த BCS (< {threshold_str}) மற்றும் உடல்நல எச்சரிக்கைகள்:**\n\n"
                        + "\n".join(items)
                        + f"\n\n**பரிந்துரை:** {action}"
                    )
                if is_hindi:
                    return (
                        f"**कम BCS (< {threshold_str}) और स्वास्थ्य चेतावनी:**\n\n"
                        + "\n".join(items)
                        + f"\n\n**सुझाव:** {action}"
                    )
                if is_hinglish:
                    return (
                        f"**Low BCS (< {threshold_str}) aur Health Warnings:**\n\n"
                        + "\n".join(items)
                        + f"\n\n**Action:** {action}"
                    )
                if is_tanglish:
                    return (
                        f"**Low BCS (< {threshold_str}) & Health Warnings Maadugal:**\n\n"
                        + "\n".join(items)
                        + f"\n\n**Action Plan:** {action}"
                    )
                return (
                    f"**Health Warnings & Disease Alerts:**\n\n"
                    + "\n".join(items)
                    + f"\n\n**Veterinary Action Plan:**\n• {action}"
                )
            if is_tamil:
                return f"ஐயா, நல்ல செய்தி! உங்கள் பண்ணையில் BCS {threshold_str}-க்குக் கீழ் உள்ள மாடுகள் எதுவும் இல்லை."
            if is_hindi:
                return f"सर, अच्छी खबर है! आपके फार्म में BCS {threshold_str} से कम वाली कोई गाय नहीं है।"
            if is_hinglish:
                return f"Sir, abhi farm mein BCS {threshold_str} se kam wali koi gaay nahi hai."
            if is_tanglish:
                return f"Sir, nalla vishayam! Farm-la BCS {threshold_str}-ku keezha sick/low-BCS cow edhuvum illa. Ella maatum nalla irukku."
            return f"Sir, no sick cattle or low-BCS (< {threshold_str}) health warnings detected."

        if is_tamil:
            return "ஐயா, உங்கள் பண்ணைச் செயல்பாடுகள் வழக்கம் போல் நடைபெறுகின்றன."
        if is_hindi:
            return "सर, आपके फार्म का काम सामान्य रूप से चल रहा है।"
        if is_hinglish:
            return "Sir, aaj aapke farm ke kaam theek chal rahe hain."
        if is_tanglish:
            return "Sir, unga farm operations nalla irukku."
        return "Sir, your farm operations are running normally."

    async def _execute_offline_fallback(self, user_text: str, history: list, farm_id: Optional[str] = None, lang: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        """Contextual multilingual fallback when LLM server is loading."""
        eff_lang = _normalize_language(user_text, lang)
        lower_u = user_text.lower()
        is_tamil = eff_lang == "ta"
        is_hindi = eff_lang == "hi"
        is_hinglish = eff_lang == "hinglish"
        is_tanglish = eff_lang == "tanglish"

        if self._is_greeting_or_introduction(user_text):
            greeting = self._generate_greeting_response(user_text)
            if not _matches_target_language(greeting, eff_lang):
                greeting = self._fallback_tool_summary("greeting", {}, user_text, lang=eff_lang)
            return greeting, {"executed": False, "tool": None, "language": eff_lang}

        target_cow = _extract_cattle_tag(user_text)
        low_bcs_intent = bool(_LOW_BCS_OVERRIDE_RE.search(user_text)) and not target_cow

        erp_tool = _match_erp_fallback_tool(user_text)
        if erp_tool and erp_tool in FARM_TOOLS:
            tool_fn = FARM_TOOLS[erp_tool]["function"]
            kwargs: Dict[str, Any] = {"farm_id": farm_id}
            sig_params = FARM_TOOLS[erp_tool].get("parameters", {}).get("properties", {})
            if target_cow and "cattle_id" in sig_params:
                kwargs["cattle_id"] = target_cow
            try:
                tool_result = await tool_fn(**kwargs)
            except Exception as exc:
                logger.exception(f"[AgentRouter] Fallback ERP tool '{erp_tool}' failed: {exc}")
                tool_result = {"farm_id": farm_id, "cattle_id": target_cow, "status": "unavailable"}
            summary = self._fallback_tool_summary(erp_tool, tool_result, user_text, lang=eff_lang)
            return summary, {
                "executed": True,
                "tool": erp_tool,
                "language": eff_lang,
                "arguments": kwargs,
                "result": tool_result,
            }

        if low_bcs_intent and "get_sick_cattle_and_health_warnings" in FARM_TOOLS:
            tool_result = await FARM_TOOLS["get_sick_cattle_and_health_warnings"]["function"](farm_id=farm_id)
            tool_result = _filter_strict_low_bcs_result(tool_result if isinstance(tool_result, dict) else {"data": tool_result})
            summary = self._fallback_tool_summary("get_sick_cattle_and_health_warnings", tool_result, user_text, lang=eff_lang)
            return summary, {
                "executed": True,
                "tool": "get_sick_cattle_and_health_warnings",
                "language": eff_lang,
                "result": tool_result,
            }

        if _BCS_QUERY_RE.search(user_text) and not target_cow:
            tool_result = await get_recent_bcs_records(farm_id=farm_id)
            summary = self._fallback_tool_summary("get_recent_bcs_records", tool_result, user_text, lang=eff_lang)
            return summary, {
                "executed": True,
                "tool": "get_recent_bcs_records",
                "language": eff_lang,
                "result": tool_result,
            }

        if target_cow and "get_cattle_profile" in FARM_TOOLS:
            tool_result = await FARM_TOOLS["get_cattle_profile"]["function"](cattle_id=target_cow, farm_id=farm_id)
            summary = self._fallback_tool_summary("get_cattle_profile", tool_result, user_text, lang=eff_lang)
            return summary, {
                "executed": True,
                "tool": "get_cattle_profile",
                "language": eff_lang,
                "result": tool_result,
                "proof_images": tool_result.get("proof_images", []) if isinstance(tool_result, dict) else [],
            }

        if _is_inventory_query(lower_u) and "get_warehouse_inventory" in FARM_TOOLS:
            item_q = _normalize_inventory_item_query(user_text)
            tool_result = await FARM_TOOLS["get_warehouse_inventory"]["function"](item_query=item_q, farm_id=farm_id)
            summary = self._fallback_tool_summary("get_warehouse_inventory", tool_result, user_text, lang=eff_lang)
            return summary, {
                "executed": True,
                "tool": "get_warehouse_inventory",
                "language": eff_lang,
                "result": tool_result,
            }

        if is_tamil:
            resp = "ஐயா, நான் உங்கள் பண்ணைக் கேள்விகளுக்கு உதவ தயாராக உள்ளேன்."
        elif is_hindi:
            resp = "सर, मैं आपके डेयरी फार्म से जुड़े सवालों के लिए तैयार हूँ।"
        elif is_hinglish:
            resp = "Sir, main aapke farm ke sawalon ke liye ready hoon."
        elif is_tanglish:
            resp = "Sir, naan unga farm kelvigalukku help panna ready-ah irukken."
        else:
            resp = "Sir, I am listening and ready to assist you as your farm supervisor."
        if not _matches_target_language(resp, eff_lang):
            resp = self._fallback_tool_summary("default", {}, user_text, lang=eff_lang)
        return resp, {"executed": False, "tool": None, "language": eff_lang}


tool_router = AgentRouter()



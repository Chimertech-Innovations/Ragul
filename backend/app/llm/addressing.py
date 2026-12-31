import logging
import re
from typing import Any, Optional

logger = logging.getLogger("ragul_addressing")

_INVALID_FARM_ID_SENTINELS = frozenset(
    {"", "none", "null", "undefined", "unauthenticated", "all", "authorized_farm"}
)

_PLACEHOLDER_OWNER_NAMES = frozenset(
    {
        "",
        "test farmer",
        "ragul farmer",
        "unknown",
        "n/a",
        "na",
        "none",
        "null",
        "undefined",
        "demo farmer",
        "test user",
        "authorized farm owner",
        "farm owner",
        "default",
        "placeholder",
        "-",
        "--",
    }
)

OWNER_BY_ID_SQL = """
SELECT u.name AS owner_name
FROM public.farms f
LEFT JOIN public.users u ON u.id = f.user_id
WHERE f.id = $1
LIMIT 1
"""

OWNER_BY_FIREBASE_ID_SQL = """
SELECT u.name AS owner_name
FROM public.farms f
LEFT JOIN public.users u ON u.id = f.user_id
WHERE f.firebase_farm_id = $1
LIMIT 1
"""

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_owner_name(raw_name: Optional[Any]) -> Optional[str]:
    """Strips whitespace and returns None for blank or placeholder/seed labels."""
    if raw_name is None:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", str(raw_name)).strip()
    if not cleaned:
        return None
    if cleaned.lower() in _PLACEHOLDER_OWNER_NAMES:
        return None
    return cleaned


def _norm_lang(lang: Optional[str]) -> str:
    raw = (lang or "en").strip().lower()
    if raw in {"ta", "tamil"}:
        return "ta"
    if raw == "tanglish":
        return "tanglish"
    if raw in {"hi", "hindi"}:
        return "hi"
    if raw == "hinglish":
        return "hinglish"
    return "en"


def format_greeting(
    owner_name: Optional[str] = None,
    lang: str = "en",
    include_intro: bool = False,
) -> str:
    """Builds a gender-neutral or name-addressed greeting without Sir/Madam."""
    name = normalize_owner_name(owner_name)
    code = _norm_lang(lang)

    if code == "ta":
        greeting = f"வணக்கம் {name}!" if name else "வணக்கம்!"
        if include_intro:
            return (
                f"{greeting} நான் **ராகுல் (RAGUL)**, உங்கள் PashuX AI "
                "பால் பண்ணை மேற்பார்வையாளர்."
            )
        return greeting

    if code == "tanglish":
        greeting = f"Vanakkam {name}!" if name else "Vanakkam!"
        if include_intro:
            return (
                f"{greeting} Naan **RAGUL**, ungal PashuX AI "
                "Dairy Farm Supervisor."
            )
        return greeting

    if code == "hi":
        greeting = f"नमस्ते {name}!" if name else "नमस्ते!"
        if include_intro:
            return (
                f"{greeting} मैं **राहुल (RAGUL)**, आपका PashuX AI "
                "डेयरी फार्म सुपरवाइज़र।"
            )
        return greeting

    if code == "hinglish":
        greeting = f"Namaste {name}!" if name else "Namaste!"
        if include_intro:
            return (
                f"{greeting} Main **RAGUL**, aapka PashuX AI "
                "Dairy Farm Supervisor."
            )
        return greeting

    greeting = f"Hello {name}!" if name else "Hello!"
    if include_intro:
        return (
            f"{greeting} I am **RAGUL**, your PashuX AI "
            "Dairy Farm Supervisor."
        )
    return greeting


def prefix_address(
    text: str,
    owner_name: Optional[str] = None,
    lang: str = "en",
) -> str:
    """Prefixes text with the normalized farm owner name when available."""
    body = (text or "").strip()
    name = normalize_owner_name(owner_name)

    if not body:
        return format_greeting(name, lang=lang) if name else ""
    if not name:
        return body

    if body.startswith(f"{name},") or body.startswith(f"{name}!"):
        return body

    return f"{name}, {body}"


def format_addressing_instruction(owner_name: Optional[str] = None) -> str:
    """Returns a concise system-prompt instruction for addressing the farm owner."""
    name = normalize_owner_name(owner_name)
    if name:
        return (
            'ADDRESSING RULE: Never use gendered honorifics like "Sir", "Madam", '
            '"Sam Sir", "ஐயா", "சார்", "சாம் சர்", "सर", or "सैम सर". '
            f'Address the farm owner naturally by their name ("{name}") when appropriate.'
        )
    return (
        'ADDRESSING RULE: Never use gendered honorifics like "Sir", "Madam", '
        '"Sam Sir", "ஐயா", "சார்", "சாம் சர்", "सर", or "सैम सर". '
        "Address the farmer directly in a warm, gender-neutral manner."
    )


async def fetch_owner_name(pool: Any, farm_id: Any) -> Optional[str]:
    """Fetches and normalizes the owner's users.name for a farm by id (int) or firebase_farm_id (str)."""
    if pool is None or farm_id is None:
        return None

    if isinstance(farm_id, bool):
        return None

    if isinstance(farm_id, int):
        query = OWNER_BY_ID_SQL
        param: Any = farm_id
    else:
        raw_id = str(farm_id).strip()
        if not raw_id or raw_id.lower() in _INVALID_FARM_ID_SENTINELS:
            return None
        if raw_id.isdigit():
            query = OWNER_BY_ID_SQL
            param = int(raw_id)
        else:
            query = OWNER_BY_FIREBASE_ID_SQL
            param = raw_id

    try:
        if hasattr(pool, "acquire"):
            async with pool.acquire() as conn:
                raw_name = await conn.fetchval(query, param)
        elif hasattr(pool, "fetchval"):
            raw_name = await pool.fetchval(query, param)
        else:
            return None
        return normalize_owner_name(raw_name)
    except Exception as exc:
        logger.warning("[Addressing] Failed to fetch owner name for farm_id=%r: %s", farm_id, exc)
        return None

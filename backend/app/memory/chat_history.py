"""Chat history in public.chat_messages, always scoped by farm_id and session_id."""
import logging

from ..database.supabase_client import supabase_db

log = logging.getLogger("ragul.history")


def _db_id(value):
    """int for bigint columns; anything else (for example a UUID) is passed unchanged."""
    text = str(value)
    return int(text) if text.isdigit() else text


async def load(ctx, farm_id, session_id: str, limit: int = 10) -> list:
    if ctx is None:  # AUTH_MODE=off: no verified user, so no stored history
        return []
    try:
        rows = await supabase_db.fetch_all(
            """
            SELECT role, content FROM public.chat_messages
            WHERE farm_id = $1 AND session_id = $2
            ORDER BY created_at DESC, id DESC
            LIMIT $3
            """,
            _db_id(farm_id), session_id, limit,
        )
    except Exception:
        log.exception("could not load chat history")
        return []
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


async def save(ctx, farm_id, session_id: str, role: str, content: str, detected_language: str = None) -> None:
    if ctx is None:
        return
    try:
        await supabase_db.execute(
            """
            INSERT INTO public.chat_messages (session_id, user_id, farm_id, role, content, language)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            session_id, _db_id(ctx.user_id), _db_id(farm_id), role, content, detected_language,
        )
    except Exception:
        log.exception("could not save chat message")

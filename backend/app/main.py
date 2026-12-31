import json
import logging
import os
import re
import base64
import unicodedata
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Optional, List, Dict, Any
import httpx

from fastapi import (
    FastAPI,
    Request,
    WebSocket,
    WebSocketDisconnect,
    HTTPException,
    Query,
    Response,
    File,
    UploadFile,
    Form
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, model_validator

from .config import settings
from .database.supabase_client import supabase_db
from .tools.farm_tools import (
    FARM_TOOLS,
    get_farm_overview as fetch_farm_overview,
    get_estrus_and_heat_alerts,
    get_feed_and_nutrition,
    get_cameras_status,
    get_cow_activity_history,
    get_cattle_profile,
    get_cctv_proof_and_images,
    get_farm_herd_summary,
    get_single_day_cattle_graphical_analytics
)
from .llm.addressing import format_greeting
from .llm.router import tool_router
from .memory.session_manager import session_manager
from .audio.vad import vad_processor
from .audio.stt import stt_engine, detect_language_from_text
from .audio.tts import tts_engine, build_speech_text, TTS_VOICE_CONFIG
from .auth import (
    AuthError,
    AuthSettings,
    FARM_LOOKUP_SQL,
    authenticate_websocket,
    install_auth,
    resolve_farm_id,
)
from .memory import chat_history

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ragul_api")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logger.warning("Invalid integer for env %s=%r; using default %d", name, raw, default)
        return default


def _cors_origins() -> List[str]:
    raw = os.getenv("CORS_ORIGINS", "*").strip()
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    return origins or ["*"]


def _media_storage_prefixes() -> List[str]:
    raw = os.getenv("SUPABASE_MEDIA_PREFIXES", "").strip()
    return [prefix.strip().strip("/") for prefix in raw.split(",") if prefix.strip().strip("/")]


def _trim_unicode_safe(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if text[max_chars].isspace():
        return text[:max_chars].strip()
    cut = max_chars
    while cut > 0 and not text[cut - 1].isspace():
        cut -= 1
    if cut > 0:
        return text[:cut].strip()
    cut = max_chars
    while cut > 0 and unicodedata.category(text[cut])[0] == "M":
        cut -= 1
    if cut == 0:
        cut = max_chars
        while cut < len(text) and unicodedata.category(text[cut])[0] == "M":
            cut += 1
    return text[:cut].strip()


def _build_tts_url_text(
    response_text: str,
    language: str = "en",
    owner_name: Optional[str] = None,
) -> str:
    clean_speech = build_speech_text(response_text, lang=language, owner_name=owner_name).strip()
    max_chars = _env_int("TTS_URL_MAX_CHARS", 0)
    return _trim_unicode_safe(clean_speech, max_chars)


def _build_ws_snippet(
    response_text: str,
    language: str = "en",
    owner_name: Optional[str] = None,
) -> str:
    snippet = build_speech_text(response_text, lang=language, owner_name=owner_name).strip()
    max_chars = _env_int("TTS_SNIPPET_MAX_CHARS", 0)
    return _trim_unicode_safe(snippet, max_chars)


def _build_public_base_url(http_req: Request) -> str:
    """Resolves public-facing base URL, honoring PUBLIC_BASE_URL and reverse-proxy HTTPS headers."""
    configured = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured

    fwd_proto = (http_req.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = fwd_proto if fwd_proto in {"http", "https"} else http_req.url.scheme

    fwd_host = (http_req.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    host = fwd_host or (http_req.headers.get("host") or "").strip() or http_req.url.netloc
    host_only = host.split(":")[0].lower()

    is_local = host_only in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
    is_managed_https_host = host_only.endswith((".up.railway.app", ".railway.app", ".onrender.com"))
    has_railway_env = bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID"))
    if scheme == "http" and not is_local and (is_managed_https_host or has_railway_env):
        scheme = "https"

    return f"{scheme}://{host}".rstrip("/")


async def _has_public_table(table_name: str) -> bool:
    row = await supabase_db.fetch_one(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = $1
        LIMIT 1
        """,
        table_name,
    )
    return bool(row)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing RAGUL Supabase PostgreSQL Connection Pool...")
    try:
        await supabase_db.get_pool()
        f_count = await supabase_db.fetch_val("SELECT count(*) FROM public.farms") or 0
        c_count = await supabase_db.fetch_val("SELECT count(*) FROM public.cattles") or 0
        table_count = await supabase_db.fetch_val(
            "SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE table_schema = 'public'"
        )
        logger.info(
            "Connected to Supabase PostgreSQL: %s farms, %s cattle, %s public tables.",
            f_count,
            c_count,
            table_count,
        )
    except Exception:
        logger.exception("Supabase PostgreSQL initialization or public schema query failed")
    yield
    await supabase_db.close()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="RAGUL Voice-First AI Dairy Farm Supervisor API with Input STT, Reasoning, and Output TTS Pipeline",
    lifespan=lifespan
)

async def farm_lookup(uid: str):
    rows = await supabase_db.fetch_all(FARM_LOOKUP_SQL, uid)
    return [(r["user_id"], r["farm_id"]) for r in rows]


_auth_settings = AuthSettings.from_env()
# /api/tts stays public because audio players open audio_url without a header.
install_auth(
    app,
    settings=replace(
        _auth_settings,
        public_paths=_auth_settings.public_paths + ("/", "/favicon.ico", "/api/tts"),
    ),
    lookup=farm_lookup,
)

# Added after auth so CORS wraps it and 401/403 replies keep CORS headers.
_allowed_origins = _cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=_allowed_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# =========================================================================
# ROOT & SERVICE DISCOVERY
# =========================================================================

@app.get("/", tags=["system"])
async def root():
    """Service discovery dashboard preventing 404 on root."""
    return {
        "status": "online",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "description": "RAGUL Voice-First AI Dairy Farm Supervisor API",
        "interactive_docs": "/docs",
        "redoc": "/redoc",
        "health": "/api/health",
        "pipelines": {
            "input_speech_to_text": {
                "endpoint": "POST /api/stt",
                "format": "multipart/form-data (upload audio file)",
                "description": "Transcribes spoken audio into text"
            },
            "output_text_to_speech": {
                "http_audio_link": "GET /api/tts?text={text}&language={language}",
                "post_synthesis": "POST /api/tts",
                "format": "audio/mpeg stream",
                "description": "Synthesizes text into spoken speech MP3 stream"
            },
            "full_voice_chat_pipeline": {
                "voice_upload": "POST /api/chat/audio",
                "text_or_base64_chat": "POST /api/chat",
                "websocket_stream": "ws://localhost:8000/api/ws/voice"
            }
        }
    }


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


# =========================================================================
# DATA SCHEMAS
# =========================================================================

class ChatRequest(BaseModel):
    message: Optional[str] = None
    audio_base64: Optional[str] = None
    filename: Optional[str] = "audio.wav"
    session_id: Optional[str] = None
    language: Optional[str] = "auto"
    farm_id: Optional[str] = None
    uid: Optional[str] = None
    user_id: Optional[str] = None
    return_audio_base64: Optional[bool] = False

    @model_validator(mode="after")
    def validate_message_or_audio(self) -> "ChatRequest":
        has_message = bool(self.message and self.message.strip())
        has_audio = bool(self.audio_base64 and self.audio_base64.strip())
        if not has_message and not has_audio:
            raise ValueError("Either 'message' (text) or 'audio_base64' (audio data) must be provided.")
        return self


class ChatResponse(BaseModel):
    status: str = "success"
    authenticated: bool = True
    session_id: str
    user_text: str
    response: str
    speech_text: Optional[str] = None
    audio_url: Optional[str] = None
    audio_base64: Optional[str] = None
    tool_meta: Optional[Dict[str, Any]] = None
    proof_images: Optional[List[Dict[str, Any]]] = None
    detected_language: str
    stt_confidence: Optional[float] = None
    uid: Optional[str] = None
    farm_id: Optional[str] = None
    farm_name: Optional[str] = None
    user_name: Optional[str] = None


class TTSRequest(BaseModel):
    text: str
    language: Optional[str] = "en"
    owner_name: Optional[str] = None
    return_base64: Optional[bool] = False


# =========================================================================
# TELEMETRY & HEALTH
# =========================================================================

@app.get("/api/health")
async def health_check():
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "database": "Supabase PostgreSQL",
        "llm_provider": settings.LLM_PROVIDER,
        "vad_loaded": vad_processor.model is not None,
        "stt_loaded": stt_engine.model is not None,
        "tts_engine": settings.TTS_ENGINE
    }


@app.get("/api/media/image")
async def get_media_image(path: str = Query(...)):
    """Proxies and caches camera detection proof images from private Supabase Storage."""
    clean_path = path.lstrip("/")
    supabase_url = settings.SUPABASE_URL.rstrip("/")
    key = settings.SUPABASE_KEY
    storage_url = f"{supabase_url}/storage/v1/object/authenticated/pashux-activity-images/{clean_path}"

    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            r = await client.get(storage_url, headers=headers)
            if r.status_code == 200:
                media_type = r.headers.get("content-type", "image/jpeg")
                return Response(
                    content=r.content,
                    media_type=media_type,
                    headers={
                        "Cache-Control": "public, max-age=86400",
                        "Access-Control-Allow-Origin": "*"
                    }
                )

            filename = clean_path.split("/")[-1]
            candidate_prefixes = _media_storage_prefixes()
            for prefix in candidate_prefixes:
                alt_path = f"{prefix}/{filename}"
                if alt_path == clean_path:
                    continue
                alt_url = f"{supabase_url}/storage/v1/object/authenticated/pashux-activity-images/{alt_path}"
                alt_r = await client.get(alt_url, headers=headers)
                if alt_r.status_code == 200:
                    media_type = alt_r.headers.get("content-type", "image/jpeg")
                    return Response(
                        content=alt_r.content,
                        media_type=media_type,
                        headers={
                            "Cache-Control": "public, max-age=86400",
                            "Access-Control-Allow-Origin": "*"
                        }
                    )

            raise HTTPException(status_code=404, detail="Image not found in farm storage")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Media] Error proxying image: {e}")
        raise HTTPException(status_code=404, detail="Could not retrieve camera image")


@app.get("/api/farm/overview")
async def get_farm_overview_endpoint(
    http_req: Request,
    farm_id: Optional[str] = Query(None),
):
    effective_farm_id = resolve_farm_id(http_req, farm_id)
    try:
        overview = await fetch_farm_overview(effective_farm_id)
        return overview
    except Exception as e:
        logger.error(f"[API] Error in get_farm_overview: {e}")
        return {
            "farm_name": "PashuX Dairy Farm",
            "farm_code": "FARM_MAIN",
            "monitored_cattle_count": 0,
            "total_activities_detected": 0,
            "active_estrus_count": 0,
            "cameras_connected": 0,
            "cameras": [],
            "error": "Database currently offline or paused"
        }


@app.get("/api/farm/activities")
@app.get("/api/activities")
async def get_farm_activities(
    http_req: Request,
    farm_id: Optional[str] = Query(None),
    activity_type: Optional[str] = Query(None),
    camera_id: Optional[str] = Query(None),
    cattle_id: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100)
):
    farm_id = resolve_farm_id(http_req, None if farm_id == "all" else farm_id)
    try:
        if not await _has_public_table("farm_activities"):
            return []

        query = """
            SELECT
                activity_id, farm_id, camera_id, cattle_id, worker_id,
                activity_type, detection_date, start_time, end_time,
                activity_duration, confidence_score, description,
                captured_image_storage_path, captured_video_storage_path,
                video_source, status, created_at
            FROM public.farm_activities
            WHERE 1=1
        """
        params: List[Any] = []
        params.append(farm_id)
        query += f" AND farm_id::text = ${len(params)}"
        if activity_type and activity_type != "all":
            params.append(activity_type)
            query += f" AND activity_type = ${len(params)}"
        if camera_id and camera_id != "all":
            params.append(camera_id)
            query += f" AND camera_id = ${len(params)}"
        if cattle_id and cattle_id != "all":
            params.append(f"%{cattle_id}%")
            query += f" AND cattle_id ILIKE ${len(params)}"

        params.append(limit)
        query += f" ORDER BY start_time DESC LIMIT ${len(params)};"
        rows = await supabase_db.fetch_all(query, *params)

        result = []
        for r in rows:
            d = dict(r)
            if d.get("captured_image_storage_path"):
                d["image_url"] = f"/api/media/image?path={d['captured_image_storage_path']}"
            result.append(d)
        return result
    except Exception as e:
        logger.error(f"[API] Error fetching farm activities: {e}")
        return []


@app.get("/api/farm/cameras")
async def get_farm_cameras_endpoint(http_req: Request, farm_id: Optional[str] = Query(None)):
    farm_id = resolve_farm_id(http_req, farm_id)
    try:
        return await get_cameras_status(farm_id)
    except Exception as e:
        logger.error(f"[API] Error in get_farm_cameras: {e}")
        return {"cameras": [], "total_cameras": 0, "active_cameras": 0}


@app.get("/api/cows/{cow_id}")
async def get_cow_detail(cow_id: str, http_req: Request, farm_id: Optional[str] = Query(None)):
    farm_id = resolve_farm_id(http_req, farm_id)
    try:
        summary = await get_cow_activity_history(cow_id, farm_id)
        if not summary or summary.get("status") == "not_found":
            profile = await get_cattle_profile(cow_id, farm_id)
            if profile and profile.get("found") and str(profile.get("farm_id")) == str(farm_id):
                return {
                    **profile,
                    "status": "success",
                    "total_events_logged": 0,
                    "activities": [],
                    "history": [],
                }
        return summary
    except Exception as e:
        logger.error(f"[API] Error getting cow detail for {cow_id}: {e}")
        return {"cattle_id": cow_id, "activities": []}


@app.get("/api/farm/analytics")
async def get_farm_analytics_endpoint(http_req: Request, farm_id: Optional[str] = Query(None)):
    """Provides ground-truth cattle statistics and vision telemetry for Apache ECharts visualization."""
    farm_id = resolve_farm_id(http_req, farm_id)
    try:
        herd = await get_farm_herd_summary(farm_id)
        activity = await get_single_day_cattle_graphical_analytics(farm_id, target_date="yesterday")
        return {
            "status": "success",
            "herd": herd,
            "activity": activity
        }
    except Exception as e:
        logger.error(f"[API] Error generating analytics: {e}")
        return {
            "status": "fallback",
            "herd": {
                "total_registered_cattle": 0,
                "average_bcs_score": 0.0,
                "average_weight_kg": 0.0,
                "breed_breakdown": [],
                "active_cameras_count": 0
            },
            "activity": {
                "total_vision_events": 0,
                "unique_cattle_count": 0,
                "cattle_details": []
            }
        }


# =========================================================================
# OUTPUT TEXT-TO-SPEECH (TTS) AUDIO PIPELINE & HTTP LINKS
# =========================================================================

@app.get("/api/tts")
async def get_tts_audio_stream(
    text: str = Query(..., description="Text string to synthesize to speech audio"),
    language: Optional[str] = Query("en", description="Target language: en, ta, hi, tanglish, or hinglish"),
    owner_name: Optional[str] = Query(None, description="Optional farm owner name for natural addressing"),
):
    """
    Playable Direct HTTP Audio Link for Text-to-Speech (TTS).
    Uses the per-language TTS_VOICE_CONFIG map (en, ta, hi, tanglish, hinglish)
    with safe fallback to gTTS when a provider key/voice is not configured.
    <audio src="http://localhost:8000/api/tts?text=Hello&language=en" autoplay controls />
    """
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="Text query parameter is required.")

    audio_bytes, tts_meta = await tts_engine.synthesize_with_meta(
        text,
        language=language or "en",
        owner_name=owner_name,
    )
    if not audio_bytes:
        raise HTTPException(status_code=500, detail="Failed to synthesize speech audio.")

    return Response(
        content=audio_bytes,
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": "inline; filename=ragul_speech.mp3",
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
            "X-TTS-Provider": str(tts_meta.get("provider", "edge_tts")),
            "X-TTS-Voice": str(tts_meta.get("voice", "")),
            "X-TTS-Language": str(tts_meta.get("voice_language", language or "en")),
            "X-TTS-Fallback": str(bool(tts_meta.get("fallback_used", False))).lower(),
        }
    )


@app.post("/api/tts")
async def post_tts_audio(request: TTSRequest):
    """
    POST Text-to-Speech endpoint.
    Uses TTS_VOICE_CONFIG (en, ta, hi, tanglish, hinglish) with safe fallback.
    Returns either raw audio/mpeg stream or JSON with base64 audio data.
    """
    if not request.text or not request.text.strip():
        raise HTTPException(status_code=400, detail="Field 'text' is required.")

    target_lang = request.language or "en"
    if request.return_base64:
        return await tts_engine.synthesize(
            request.text,
            language=target_lang,
            owner_name=request.owner_name,
        )

    audio_bytes, tts_meta = await tts_engine.synthesize_with_meta(
        request.text,
        language=target_lang,
        owner_name=request.owner_name,
    )
    if not audio_bytes:
        raise HTTPException(status_code=500, detail="Failed to synthesize speech audio.")

    return Response(
        content=audio_bytes,
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": "inline; filename=ragul_speech.mp3",
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
            "X-TTS-Provider": str(tts_meta.get("provider", "edge_tts")),
            "X-TTS-Voice": str(tts_meta.get("voice", "")),
            "X-TTS-Language": str(tts_meta.get("voice_language", target_lang)),
            "X-TTS-Fallback": str(bool(tts_meta.get("fallback_used", False))).lower(),
        }
    )


# =========================================================================
# CHATBOT API ENDPOINTS (VOICE IN -> TEXT -> LLM -> TTS OUT)
# =========================================================================

@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(http_req: Request, request: ChatRequest):
    """
    Main Chatbot Text & Base64 Audio API endpoint.
- If 'audio_base64' is provided: Converts speech to text using faster-whisper, then queries LLM.
- If 'message' is provided: Directly queries LLM.
- Automatically returns:
  1. 'response': Full assistant text response.
  2. 'audio_url': Direct streaming HTTP link to play synthesized audio.
  3. 'audio_base64': Optional inline base64 MP3 audio (if return_audio_base64=True).
    """
    user_text = ""
    stt_conf = None
    detected_lang = "en"

    if request.audio_base64 and request.audio_base64.strip():
        try:
            audio_bytes = base64.b64decode(request.audio_base64.strip())
            stt_res = await stt_engine.transcribe_file(
                file_bytes=audio_bytes,
                filename=request.filename or "audio.wav",
                language=request.language
            )
            user_text = stt_res.get("text", "").strip()
            stt_conf = stt_res.get("confidence")
            detected_lang = stt_res.get("language") or "en"
        except Exception as ex:
            logger.error(f"[ChatAPI] Error decoding base64 audio: {ex}")
            raise HTTPException(status_code=400, detail="Invalid audio_base64 data.")
    elif request.message and request.message.strip():
        user_text = request.message.strip()
        req_lang = request.language
        if req_lang and req_lang.lower() not in {"auto", "all", "multilingual", "none", "null"}:
            detected_lang = req_lang
        else:
            detected_lang = detect_language_from_text(user_text)

    if not user_text:
        raise HTTPException(
            status_code=422,
            detail="Either 'message' (text) or 'audio_base64' (audio data) must be provided."
        )

    effective_farm_id = resolve_farm_id(http_req, request.farm_id)
    ctx = getattr(http_req.state, "auth", None)
    user_name = None
    is_authenticated = ctx is not None

    session_id = await session_manager.get_or_create_session(request.session_id)
    memory_key = f"{effective_farm_id}:{session_id}"
    history = await chat_history.load(ctx, effective_farm_id, session_id)

    await chat_history.save(
        ctx,
        effective_farm_id,
        session_id=session_id,
        role="user",
        content=user_text,
        detected_language=detected_lang
    )

    try:
        response_text, tool_meta = await tool_router.process_user_message(
            user_text=user_text,
            history=history,
            session_id=memory_key,
            farm_id=effective_farm_id,
            detected_language=detected_lang
        )
        if tool_meta and tool_meta.get("language"):
            detected_lang = tool_meta["language"]
    except Exception as e:
        logger.error(f"[ChatText] Error processing user message: {e}", exc_info=True)
        owner_name = await tool_router.get_owner_name(effective_farm_id)
        if detected_lang in {"ta", "tamil"}:
            response_text = f"{format_greeting(owner_name, 'ta')} பண்ணை தகவல்களை பெறுவதில் தற்காலிக தாமதம் ஏற்பட்டுள்ளது. நான் உங்களுக்கு உதவ தயாராக உள்ளேன், உங்கள் கேள்வியை மீண்டும் கேட்கலாம்."
        elif detected_lang in {"hi", "hindi"}:
            response_text = f"{format_greeting(owner_name, 'hi')} फार्म डेटा प्राप्त करने में थोड़ी देरी हो रही है। मैं आपकी सहायता के लिए तैयार हूँ, कृपया अपना प्रश्न दोबारा पूछें।"
        elif detected_lang == "tanglish":
            response_text = f"{format_greeting(owner_name, 'tanglish')} Farm data load aagarathula konjam issue irukku. Naan ungalukku help panna ready-ah irukken, unga question-ah thirumbi kelunga."
        else:
            response_text = f"{format_greeting(owner_name, 'en')} There was a brief delay retrieving the live farm data. I am ready to help, please feel free to ask your question again."
        tool_meta = None

    proof_images = tool_meta.get("proof_images") if tool_meta else None

    await chat_history.save(
        ctx,
        effective_farm_id,
        session_id=session_id,
        role="assistant",
        content=response_text,
        detected_language=detected_lang
    )

    owner_name = await tool_router.get_owner_name(effective_farm_id)
    speech_text = build_speech_text(response_text, lang=detected_lang, owner_name=owner_name)
    url_speech_text = _trim_unicode_safe(speech_text, _env_int("TTS_URL_MAX_CHARS", 0))
    encoded_query = urllib.parse.quote_plus(url_speech_text)
    base_url = _build_public_base_url(http_req)
    audio_url = f"{base_url}/api/tts?text={encoded_query}&language={detected_lang}&v=edge_tts"

    audio_b64 = None
    if request.return_audio_base64 and speech_text:
        tts_res = await tts_engine.synthesize(speech_text, language=detected_lang, owner_name=owner_name)
        audio_b64 = tts_res.get("audio_base64")

    return ChatResponse(
        status="success",
        authenticated=is_authenticated,
        session_id=session_id,
        user_text=user_text,
        response=response_text,
        speech_text=speech_text,
        audio_url=audio_url,
        audio_base64=audio_b64,
        tool_meta=tool_meta if (tool_meta and tool_meta.get("executed")) else None,
        proof_images=proof_images,
        detected_language=detected_lang,
        stt_confidence=stt_conf,
        uid=ctx.firebase_uid if ctx else None,
        farm_id=effective_farm_id,
        farm_name=None,
        user_name=user_name
    )


@app.post("/api/chat/audio")
@app.post("/api/chat/voice")
async def chat_audio_upload_endpoint(
    http_req: Request,
    file: UploadFile = File(..., description="Recorded audio file (.wav, .mp3, .m4a, .aac, .ogg, .webm)"),
    session_id: Optional[str] = Form(None, description="Optional conversation session ID"),
    language: Optional[str] = Form("auto", description="Target language: 'auto' (default: transcribes all languages spoken), or 'ta', 'hi', 'en'"),
    farm_id: Optional[str] = Form(None, description="Optional target farm ID/UUID"),
    uid: Optional[str] = Form(None, description="User UID from Supabase Auth"),
    user_id: Optional[str] = Form(None, description="Alternative alias for User UID"),
    return_audio_base64: Optional[bool] = Form(False, description="Whether to return inline base64 audio")
):
    """
    Mobile App Full Voice Pipeline Endpoint (Multipart Form Upload).
1. Input STT: Receives audio recording file, transcribes to text with multilingual faster-whisper.
2. Reasoning: Executes autonomous database tools and LLM supervisor response.
3. Output TTS: Returns complete text response PLUS:
  - 'audio_url': Direct streaming HTTP URL to play synthesized audio.
  - 'audio_base64': Optional inline base64 MP3 if return_audio_base64 is true.
    """
    try:
        audio_bytes = await file.read()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to read audio file: {e}")

    if not audio_bytes or len(audio_bytes) < 32:
        raise HTTPException(status_code=400, detail="Uploaded audio file is empty.")

    stt_res = await stt_engine.transcribe_file(
        file_bytes=audio_bytes,
        filename=file.filename or "audio.wav",
        language=language
    )
    transcribed_text = stt_res.get("text", "").strip()
    detected_lang = stt_res.get("language", language or "auto")
    confidence = stt_res.get("confidence", 0.0)

    if not transcribed_text:
        return {
            "status": "no_speech_detected",
            "session_id": session_id or "",
            "transcript": "",
            "response": "Could not detect clear speech in the audio. Please try speaking again closer to the microphone.",
            "audio_url": None,
            "audio_base64": None,
            "detected_language": detected_lang,
            "stt_provider": stt_res.get("provider", "local_faster_whisper"),
            "stt_confidence": confidence,
            "duration": stt_res.get("duration", 0),
            "tool_meta": None,
            "proof_images": None
        }

    effective_farm_id = resolve_farm_id(http_req, farm_id)
    ctx = getattr(http_req.state, "auth", None)
    user_name = None
    is_authenticated = ctx is not None

    session_id = await session_manager.get_or_create_session(session_id)
    memory_key = f"{effective_farm_id}:{session_id}"
    history = await chat_history.load(ctx, effective_farm_id, session_id)

    await chat_history.save(
        ctx,
        effective_farm_id,
        session_id=session_id,
        role="user",
        content=transcribed_text,
        detected_language=detected_lang
    )

    try:
        response_text, tool_meta = await tool_router.process_user_message(
            user_text=transcribed_text,
            history=history,
            session_id=memory_key,
            farm_id=effective_farm_id,
            detected_language=detected_lang
        )
        if tool_meta and tool_meta.get("language"):
            detected_lang = tool_meta["language"]
    except Exception as e:
        logger.error(f"[ChatAudio] Error processing user message: {e}", exc_info=True)
        owner_name = await tool_router.get_owner_name(effective_farm_id)
        if detected_lang in {"ta", "tamil"}:
            response_text = f"{format_greeting(owner_name, 'ta')} பண்ணை தகவல்களை பெறுவதில் தற்காலிக தாமதம் ஏற்பட்டுள்ளது. நான் உங்களுக்கு உதவ தயாராக உள்ளேன், உங்கள் கேள்வியை மீண்டும் கேட்கலாம்."
        elif detected_lang in {"hi", "hindi"}:
            response_text = f"{format_greeting(owner_name, 'hi')} फार्म डेटा प्राप्त करने में थोड़ी देरी हो रही है। मैं आपकी सहायता के लिए तैयार हूँ, कृपया अपना प्रश्न दोबारा पूछें।"
        elif detected_lang == "tanglish":
            response_text = f"{format_greeting(owner_name, 'tanglish')} Farm data load aagarathula konjam issue irukku. Naan ungalukku help panna ready-ah irukken, unga question-ah thirumbi kelunga."
        else:
            response_text = f"{format_greeting(owner_name, 'en')} There was a brief delay retrieving the live farm data. I am ready to help, please feel free to ask your question again."
        tool_meta = None

    proof_images = tool_meta.get("proof_images") if tool_meta else None

    await chat_history.save(
        ctx,
        effective_farm_id,
        session_id=session_id,
        role="assistant",
        content=response_text,
        detected_language=detected_lang
    )

    owner_name = await tool_router.get_owner_name(effective_farm_id)
    speech_text = build_speech_text(response_text, lang=detected_lang, owner_name=owner_name)
    url_speech_text = _trim_unicode_safe(speech_text, _env_int("TTS_URL_MAX_CHARS", 0))
    encoded_query = urllib.parse.quote_plus(url_speech_text)
    base_url = _build_public_base_url(http_req)
    audio_url = f"{base_url}/api/tts?text={encoded_query}&language={detected_lang}&v=edge_tts"

    audio_b64 = None
    if return_audio_base64 and speech_text:
        tts_res = await tts_engine.synthesize(speech_text, language=detected_lang, owner_name=owner_name)
        audio_b64 = tts_res.get("audio_base64")

    return {
        "status": "success",
        "authenticated": is_authenticated,
        "session_id": session_id,
        "transcript": transcribed_text,
        "response": response_text,
        "speech_text": speech_text,
        "audio_url": audio_url,
        "audio_base64": audio_b64,
        "detected_language": detected_lang,
        "stt_provider": stt_res.get("provider", "local_faster_whisper"),
        "stt_confidence": confidence,
        "duration": stt_res.get("duration", 0),
        "tool_meta": tool_meta if (tool_meta and tool_meta.get("executed")) else None,
        "proof_images": proof_images,
        "uid": ctx.firebase_uid if ctx else None,
        "farm_id": effective_farm_id,
        "farm_name": None,
        "user_name": user_name
    }


# =========================================================================
# INPUT SPEECH-TO-TEXT (STT) STANDALONE
# =========================================================================

@app.post("/api/stt")
async def standalone_stt_endpoint(
    file: UploadFile = File(..., description="Audio file to transcribe (.wav, .mp3, .m4a, .aac, .ogg, .webm)"),
    language: Optional[str] = Form(None, description="Optional language code (e.g. 'ta', 'hi', 'en')")
):
    """
    Standalone Input Speech-to-Text (STT) API.
    Upload any audio file and get the multilingual transcription back.
    """
    audio_bytes = await file.read()
    if not audio_bytes or len(audio_bytes) < 32:
        raise HTTPException(status_code=400, detail="Uploaded audio file is empty.")

    return await stt_engine.transcribe_file(
        file_bytes=audio_bytes,
        filename=file.filename or "audio.wav",
        language=language
    )


# =========================================================================
# WEBSOCKET REAL-TIME AUDIO & BARGE-IN INTERRUPT STREAM
# =========================================================================

@app.websocket("/api/ws/voice")
@app.websocket("/ws/audio")
async def websocket_voice_endpoint(websocket: WebSocket):
    try:
        ctx = await authenticate_websocket(websocket)
    except AuthError:
        return

    def allowed(farm) -> bool:
        return bool(farm) and (ctx is None or str(farm) in ctx.farm_ids)

    await websocket.accept()
    session_id = await session_manager.get_or_create_session(None)
    client_farm_id: Optional[str] = ctx.farm_id if ctx else None
    logger.info(f"[WS] Voice Client Connected. Session ID: {session_id}")
    audio_buffer = bytearray()

    try:
        while True:
            data = await websocket.receive()
            if data.get("type") == "websocket.disconnect":
                logger.info(f"[WS] Voice Client Disconnected: {session_id}")
                break
            if "bytes" in data and data["bytes"]:
                chunk = data["bytes"]
                has_speech, vad_state = vad_processor.process_chunk(chunk)

                if has_speech:
                    audio_buffer.extend(chunk)
                    if vad_state == "speech_start":
                        await websocket.send_json({"type": "interrupt"})
                        await websocket.send_json({"type": "vad_status", "status": "speech"})
                    if len(audio_buffer) > 320000:
                        audio_buffer = audio_buffer[-320000:]
                elif vad_state == "speech_end":
                    if len(audio_buffer) >= 16000:
                        speech_bytes = bytes(audio_buffer)
                        audio_buffer.clear()
                        await websocket.send_json({"type": "vad_status", "status": "processing"})

                        stt_result = await stt_engine.transcribe_audio_bytes(speech_bytes)
                        user_text = stt_result.get("text", "").strip()
                        quality = stt_result.get("quality", "low_confidence")
                        confidence = stt_result.get("confidence", 0.0)

                        GHOST_HALLUCINATIONS = {
                            "thank you", "thank you.", "thank you for watching", "subtitles by",
                            "amara.org", "english subtitles", "you", "subscribe", "please subscribe",
                            "the end", "i don't know", "bye bye", "watching video", "hide over",
                            "shh", "uh", "um", "ah", "hmm", "okay", "yes", "so", "pashux", "cough",
                            "laughter", "applause", "music", "...", ".", "?", "-", "--", "huh", "oh", "er"
                        }
                        lower_text = user_text.lower().strip()
                        clean_letters = re.sub(r'[^a-zA-Z0-9\u0B80-\u0BFF\u0900-\u097F]', '', lower_text)

                        is_noise_filler = (
                            not user_text
                            or len(clean_letters) < 3
                            or quality == "low_confidence"
                            or confidence < 0.45
                            or stt_result.get("no_speech_prob", 0.0) > 0.55
                            or lower_text in GHOST_HALLUCINATIONS
                            or clean_letters in {"uh", "um", "ah", "hmm", "shh", "huh", "mm", "er", "ha", "you", "so", "oh"}
                            or any(g in lower_text for g in ["subtitles by", "amara.org", "thank you for watching", "please subscribe"])
                        )
                        if is_noise_filler:
                            logger.info(f"[WS] Dropped noise transcript: '{user_text}' (conf: {confidence:.2f}, clean: '{clean_letters}')")
                            await websocket.send_json({"type": "vad_status", "status": "idle"})
                            continue

                        await websocket.send_json({
                            "type": "user_transcript",
                            "text": user_text,
                            "language": stt_result.get("language", "auto")
                        })

                        if not allowed(client_farm_id):
                            await websocket.send_json({"type": "error", "code": "FARM_ID_REQUIRED"})
                            continue
                        history = await chat_history.load(ctx, client_farm_id, session_id)
                        stt_lang = stt_result.get("language", "auto")
                        response_text, tool_meta = await tool_router.process_user_message(
                            user_text=user_text,
                            history=history,
                            session_id=f"{client_farm_id}:{session_id}",
                            farm_id=client_farm_id,
                            detected_language=stt_lang
                        )
                        await chat_history.save(ctx, client_farm_id, session_id, "user", user_text, stt_lang)
                        await chat_history.save(ctx, client_farm_id, session_id, "assistant", response_text, stt_lang)

                        proof_images = tool_meta.get("proof_images") if tool_meta else None
                        ws_owner_name = await tool_router.get_owner_name(client_farm_id)
                        ws_speech_text = build_speech_text(response_text, lang=stt_lang, owner_name=ws_owner_name)
                        clean_snippet = _build_ws_snippet(response_text, language=stt_lang, owner_name=ws_owner_name)
                        encoded_q = urllib.parse.quote_plus(clean_snippet)
                        audio_link = f"/api/tts?text={encoded_q}&language={stt_lang}&v=edge_tts"

                        await websocket.send_json({
                            "type": "agent_response",
                            "user_text": user_text,
                            "response_text": response_text,
                            "speech_text": ws_speech_text,
                            "audio_url": audio_link,
                            "tool_meta": tool_meta,
                            "proof_images": proof_images
                        })

                        tts_audio = await tts_engine.synthesize_speech(ws_speech_text, language=stt_lang, owner_name=ws_owner_name)
                        if tts_audio:
                            await websocket.send_bytes(tts_audio)

            elif "text" in data and data["text"]:
                try:
                    payload = json.loads(data["text"])
                    if not isinstance(payload, dict):
                        await websocket.send_json({
                            "type": "error",
                            "code": "INVALID_MESSAGE",
                            "message": "Expected a JSON object payload.",
                        })
                        continue
                    msg_type = payload.get("type")
                    if msg_type == "ping":
                        await websocket.send_json({"type": "pong"})
                    elif msg_type == "reset_vad":
                        vad_processor.reset()
                        audio_buffer.clear()
                        await websocket.send_json({"type": "vad_status", "status": "idle"})
                    elif msg_type == "set_farm":
                        if not allowed(payload.get("farm_id")):
                            await websocket.send_json({"type": "error", "code": "FARM_MISMATCH"})
                            continue
                        client_farm_id = str(payload.get("farm_id"))
                        logger.info(f"[WS] Socket associated with farm_id: {client_farm_id}")
                        await websocket.send_json({"type": "farm_set", "farm_id": client_farm_id})
                    elif msg_type == "chat_text":
                        raw_text = payload.get("text")
                        user_text = raw_text.strip() if isinstance(raw_text, str) else ""
                        farm_id = payload.get("farm_id") or client_farm_id
                        if not user_text:
                            await websocket.send_json({
                                "type": "error",
                                "code": "EMPTY_MESSAGE",
                                "message": "Field 'text' is required.",
                            })
                        elif not allowed(farm_id):
                            await websocket.send_json({"type": "error", "code": "FARM_MISMATCH"})
                        else:
                            req_lang = payload.get("language") or "auto"
                            history = await chat_history.load(ctx, farm_id, session_id)
                            response_text, tool_meta = await tool_router.process_user_message(
                                user_text=user_text,
                                history=history,
                                session_id=f"{farm_id}:{session_id}",
                                farm_id=farm_id,
                                detected_language=req_lang,
                            )
                            eff_lang = (tool_meta or {}).get("language") or req_lang
                            await chat_history.save(ctx, farm_id, session_id, "user", user_text, eff_lang)
                            await chat_history.save(ctx, farm_id, session_id, "assistant", response_text, eff_lang)
                            proof_images = tool_meta.get("proof_images") if tool_meta else None
                            ws_owner_name = await tool_router.get_owner_name(farm_id)
                            ws_speech_text = build_speech_text(response_text, lang=eff_lang, owner_name=ws_owner_name)
                            clean_snippet = _build_ws_snippet(response_text, language=eff_lang, owner_name=ws_owner_name)
                            encoded_q = urllib.parse.quote_plus(clean_snippet)
                            audio_link = f"/api/tts?text={encoded_q}&language={eff_lang}&v=edge_tts"

                            await websocket.send_json({
                                "type": "agent_response",
                                "user_text": user_text,
                                "response_text": response_text,
                                "speech_text": ws_speech_text,
                                "audio_url": audio_link,
                                "tool_meta": tool_meta,
                                "proof_images": proof_images
                            })
                    else:
                        await websocket.send_json({
                            "type": "error",
                            "code": "UNKNOWN_MESSAGE_TYPE",
                            "message": f"Unsupported message type: {msg_type}",
                        })
                except json.JSONDecodeError as ex:
                    logger.warning(f"[WS] Message parse error: {ex}")
                    await websocket.send_json({
                        "type": "error",
                        "code": "INVALID_MESSAGE",
                        "message": "Invalid JSON message payload.",
                    })
                except Exception as ex:
                    logger.warning(f"[WS] Message processing error: {ex}")
                    await websocket.send_json({
                        "type": "error",
                        "code": "INTERNAL_ERROR",
                        "message": "Failed to process message.",
                    })

    except WebSocketDisconnect:
        logger.info(f"[WS] Voice Client Disconnected: {session_id}")
    except Exception as e:
        logger.error(f"[WS] WebSocket Error: {e}")
        try:
            await websocket.close()
        except Exception:
            pass

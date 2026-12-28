"""
auth.py - Firebase authentication and farm isolation for RAGUL (FastAPI).

GOAL: the farm a request may touch comes ONLY from the verified Firebase ID token plus the DB:
    token sub (Firebase UID) -> public.users.uid -> users.id -> public.farms.user_id
A farm_id sent by the client can only pick among the farms that lookup returned.
Farm A must never read Farm B.

Env
  AUTH_MODE            "enforce" (default) | "off" (Phase A: no JWT, client farm_id trusted)
  FIREBASE_PROJECT_ID  required when enforcing

Requires: PyJWT[crypto]>=2.8

Wire-up (main.py)
  async def farm_lookup(uid):      # run FARM_LOOKUP_SQL, return [(user_id, farm_id), ...] as tuples
      ...
  install_auth(app, lookup=farm_lookup)
  farm_id = resolve_farm_id(request, body.farm_id)    # in EVERY route (GET: pass the query farm_id)
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Sequence

import jwt  # PyJWT
from fastapi import FastAPI, HTTPException, Request, WebSocket
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

log = logging.getLogger("ragul.auth")

FIREBASE_JWKS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"

# LEFT JOIN so a duplicated users.uid is caught even if one of those users has no farm.
# $1 is asyncpg style.
FARM_LOOKUP_SQL = """
SELECT u.id AS user_id, f.id AS farm_id
FROM public.users u
LEFT JOIN public.farms f ON f.user_id = u.id
WHERE u.uid = $1
ORDER BY f.id
"""

# async (firebase_uid) -> [(user_id, farm_id_or_None), ...]
MembershipLookup = Callable[[str], Awaitable[Sequence[tuple]]]


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        log.warning("invalid integer for env %s=%r; using default %d", name, raw, default)
        return default


@dataclass(frozen=True)
class AuthSettings:
    mode: str = "enforce"
    project_id: str = ""
    leeway_seconds: int = 10
    public_paths: tuple = ("/docs", "/openapi.json", "/redoc", "/health", "/api/health")

    @classmethod
    def from_env(cls) -> "AuthSettings":
        return cls(
            mode=os.getenv("AUTH_MODE", "enforce").strip().lower() or "enforce",
            project_id=os.getenv("FIREBASE_PROJECT_ID", "").strip(),
            leeway_seconds=max(0, _env_int("JWT_LEEWAY_SECONDS", 10)),
        )


@dataclass(frozen=True)
class AuthContext:
    user_id: str                          # public.users.id
    firebase_uid: str
    farm_ids: tuple                       # strings (contract decision D1)
    claims: dict = field(default_factory=dict, repr=False)

    @property
    def farm_id(self) -> Optional[str]:
        """The user's farm when there is exactly one, otherwise None."""
        return self.farm_ids[0] if len(self.farm_ids) == 1 else None


# No network call happens here; keys are fetched on first use and cached.
_jwks = jwt.PyJWKClient(FIREBASE_JWKS_URL)


def _verify_token(token: str, s: AuthSettings) -> dict:
    """Blocking (may fetch Google's keys). Raises jwt.PyJWTError."""
    claims = jwt.decode(
        token,
        _jwks.get_signing_key_from_jwt(token).key,
        algorithms=["RS256"],
        audience=s.project_id,
        issuer=f"https://securetoken.google.com/{s.project_id}",
        leeway=s.leeway_seconds,
        options={"require": ["exp", "iat", "aud", "iss", "sub", "auth_time"]},
    )
    sub, auth_time = claims["sub"], claims["auth_time"]
    if not isinstance(sub, str) or not sub:
        raise jwt.InvalidTokenError("empty sub")
    if not isinstance(auth_time, (int, float)) or auth_time > time.time() + s.leeway_seconds:
        raise jwt.InvalidTokenError("bad auth_time")
    return claims


async def authenticate(token: str, s: AuthSettings, lookup: Optional[MembershipLookup] = None) -> AuthContext:
    if not s.project_id or lookup is None:
        log.error("auth not configured: FIREBASE_PROJECT_ID or farm lookup missing")
        raise AuthError(500, "INTERNAL_ERROR", "Auth is not configured")
    try:
        claims = await asyncio.to_thread(_verify_token, token, s)
    except jwt.ExpiredSignatureError:
        raise AuthError(401, "TOKEN_EXPIRED", "Token expired")
    except jwt.PyJWKClientConnectionError:
        log.exception("could not fetch Firebase keys")
        raise AuthError(503, "AUTH_UNAVAILABLE", "Could not verify the token, try again")
    except jwt.PyJWTError:
        raise AuthError(401, "TOKEN_INVALID", "Token missing, malformed or wrongly signed")

    uid = claims["sub"]
    try:
        rows = list(await lookup(uid))
    except Exception:
        log.exception("farm lookup failed")
        raise AuthError(503, "AUTH_UNAVAILABLE", "Could not check farm access, try again")

    user_ids = {str(user_id) for user_id, _ in rows}
    if len(user_ids) > 1:
        log.error("duplicate users.uid, user ids=%s", sorted(user_ids))
        raise AuthError(403, "ACCOUNT_CONFLICT", "Login is linked to more than one user record")
    farm_ids = tuple(str(farm_id) for _, farm_id in rows if farm_id is not None)
    if not farm_ids:
        raise AuthError(403, "NO_FARM_ACCESS", "User is not linked to a farm")
    return AuthContext(user_id=user_ids.pop(), firebase_uid=uid, farm_ids=farm_ids, claims=claims)


def _bearer(header: Optional[str]) -> Optional[str]:
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    return token.strip() or None if scheme.lower() == "bearer" else None


def _envelope(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


class JWTFarmIsolationMiddleware(BaseHTTPMiddleware):
    """HTTP only (Starlette passes WebSocket scopes through untouched; use authenticate_websocket)."""

    def __init__(self, app, settings: AuthSettings, lookup: Optional[MembershipLookup] = None):
        super().__init__(app)
        self.s, self.lookup = settings, lookup

    async def dispatch(self, request: Request, call_next):
        if self.s.mode == "off" or request.method == "OPTIONS" or request.url.path in self.s.public_paths:
            return await call_next(request)
        token = _bearer(request.headers.get("authorization"))
        if not token:
            return _envelope(401, "UNAUTHORIZED", "Missing bearer token")
        try:
            ctx = await authenticate(token, self.s, self.lookup)
        except AuthError as e:
            log.warning("auth rejected path=%s code=%s", request.url.path, e.code)
            return _envelope(e.status, e.code, e.message)
        request.state.auth = ctx
        started = time.perf_counter()
        response = await call_next(request)
        # Gate 5 audit log. Log session_id and the tool used inside the route as well.
        farm = getattr(request.state, "farm_id", None) or ",".join(ctx.farm_ids)
        log.info("audit user=%s farm=%s %s %s -> %s %.0fms", ctx.user_id, farm, request.method,
                 request.url.path, response.status_code, (time.perf_counter() - started) * 1000)
        return response


def resolve_farm_id(request: Request, body_farm_id: Optional[str] = None) -> str:
    """The single place that decides which farm a request may touch. Pass the result to EVERY SQL tool."""
    ctx: Optional[AuthContext] = getattr(request.state, "auth", None)
    if ctx is None:
        auth_mode = getattr(getattr(request.app.state, "auth_settings", None), "mode", "enforce")
        if auth_mode != "off":
            raise AuthError(401, "UNAUTHORIZED", "Authentication required")
        if not body_farm_id:                       # Phase A only: client is trusted
            raise HTTPException(422, "farm_id is required while AUTH_MODE=off")
        return str(body_farm_id)

    if body_farm_id not in (None, ""):
        farm_id = str(body_farm_id)
        if farm_id not in ctx.farm_ids:
            log.warning("FARM_MISMATCH user=%s farms=%s asked=%r", ctx.user_id, ctx.farm_ids, farm_id)
            raise AuthError(403, "FARM_MISMATCH", "farm_id does not belong to the authenticated user")
    elif ctx.farm_id is not None:
        farm_id = ctx.farm_id
    else:
        raise AuthError(400, "FARM_ID_REQUIRED", "This user has several farms; send farm_id")
    request.state.farm_id = farm_id
    return farm_id


async def authenticate_websocket(websocket: WebSocket) -> Optional[AuthContext]:
    """Call before websocket.accept() in /ws/audio. Closes with 4401 and raises AuthError on failure."""
    s: AuthSettings = websocket.app.state.auth_settings
    if s.mode == "off":
        return None
    token = _bearer(websocket.headers.get("authorization"))
    try:
        if not token:
            raise AuthError(401, "UNAUTHORIZED", "Missing bearer token")
        return await authenticate(token, s, websocket.app.state.auth_lookup)
    except AuthError:
        await websocket.close(code=4401)
        raise


def install_auth(app: FastAPI, settings: Optional[AuthSettings] = None, lookup: Optional[MembershipLookup] = None) -> None:
    settings = settings or AuthSettings.from_env()
    app.state.auth_settings, app.state.auth_lookup = settings, lookup
    app.add_middleware(JWTFarmIsolationMiddleware, settings=settings, lookup=lookup)

    @app.exception_handler(AuthError)
    async def _auth_error(_: Request, exc: AuthError):
        return _envelope(exc.status, exc.code, exc.message)

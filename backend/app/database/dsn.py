import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv


def load_database_environment() -> None:
    """Load backend and working-directory .env files without overriding process variables."""
    module_backend = Path(__file__).resolve().parents[2]
    candidates = (
        module_backend / ".env",
        Path.cwd() / ".env",
        module_backend.parent / ".env",
    )

    loaded = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in loaded and resolved.is_file():
            load_dotenv(resolved, override=False)
            loaded.add(resolved)


load_database_environment()


def normalize_asyncpg_dsn(dsn: str) -> str:
    """Normalize a PostgreSQL DSN for asyncpg and prefer IPv4 transaction pooling."""
    dsn = (dsn or "").strip()
    if not dsn:
        return ""

    dsn = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    dsn = dsn.replace("postgres://", "postgresql://", 1)

    parts = urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres"):
        raise ValueError("DATABASE_URL must use a PostgreSQL URL scheme")

    hostname = parts.hostname or ""
    port = parts.port or 5432
    username = parts.username or ""

    if "pooler.supabase.com" in hostname:
        pooler_host = hostname
    elif hostname.startswith("db.") and hostname.endswith(".supabase.co"):
        project_ref = hostname.removeprefix("db.").removesuffix(".supabase.co")
        pooler_host = os.getenv("SUPABASE_POOLER_HOST", "").strip()
        if not pooler_host:
            region = os.getenv("SUPABASE_POOLER_REGION", "").strip()
            pooler_host = f"aws-0-{region}.pooler.supabase.com" if region else "aws-0-ap-northeast-1.pooler.supabase.com"

        if ":" not in username and username:
            username = f"{username}.{project_ref}"
        hostname = pooler_host
        port = 6543
    elif hostname.endswith("pooler.supabase.com"):
        pooler_host = hostname
    else:
        pooler_host = hostname

    if pooler_host.endswith("pooler.supabase.com"):
        port = 6543
        if ":" not in username and username and "." not in username:
            project_ref = os.getenv("SUPABASE_PROJECT_REF", "").strip()
            if project_ref:
                username = f"{username}.{project_ref}"

    password = parts.password
    if password is None:
        userinfo = username
    else:
        userinfo = f"{username}:{password}"

    netloc = userinfo + ("@" if userinfo else "")
    netloc += f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    netloc += f":{port}"

    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))

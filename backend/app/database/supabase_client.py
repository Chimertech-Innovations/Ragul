import os
import asyncio
import logging
import asyncpg
from typing import Optional, List, Dict, Any
from .dsn import normalize_asyncpg_dsn

logger = logging.getLogger("ragul_supabase_client")

def get_clean_database_url() -> str:
    dsn = normalize_asyncpg_dsn(os.getenv("DATABASE_URL", ""))
    if dsn:
        logger.debug("[SupabaseClient] DATABASE_URL normalized for asyncpg transaction pooling")
    return dsn

class SupabasePoolManager:
    _pool: Optional[asyncpg.Pool] = None
    _loop: Optional[asyncio.AbstractEventLoop] = None

    @classmethod
    async def get_pool(cls) -> asyncpg.Pool:
        current_loop = asyncio.get_running_loop()
        if cls._pool is None or cls._loop != current_loop:
            dsn = get_clean_database_url()
            if not dsn:
                raise ValueError("DATABASE_URL is not set in environment or .env")
            try:
                cls._pool = await asyncpg.create_pool(
                    dsn=dsn,
                    min_size=2,
                    max_size=10,
                    timeout=10,
                    command_timeout=10,
                    statement_cache_size=0,
                )
                cls._loop = current_loop
                logger.info("[SupabaseClient] Connected successfully to Supabase PostgreSQL pool.")
            except Exception as e:
                logger.error(f"[SupabaseClient] Error connecting to Supabase pool: {e}")
                raise e
        return cls._pool

    @classmethod
    async def fetch_all(cls, query: str, *args) -> List[Dict[str, Any]]:
        """Executes a SELECT query and returns rows as dictionaries with auto-reconnect."""
        for attempt in range(2):
            try:
                pool = await cls.get_pool()
                async with pool.acquire() as conn:
                    records = await conn.fetch(query, *args)
                    return [dict(r) for r in records]
            except Exception as e:
                if attempt == 0:
                    cls._pool = None
                    await asyncio.sleep(0.5)
                else:
                    logger.error("[SupabaseClient] fetch_all failed: %s", e, exc_info=True)
                    raise
        raise RuntimeError("Supabase query failed")

    @classmethod
    async def fetch_one(cls, query: str, *args) -> Optional[Dict[str, Any]]:
        """Executes a query and returns single row as dictionary with auto-reconnect."""
        for attempt in range(2):
            try:
                pool = await cls.get_pool()
                async with pool.acquire() as conn:
                    record = await conn.fetchrow(query, *args)
                    return dict(record) if record else None
            except Exception as e:
                if attempt == 0:
                    cls._pool = None
                    await asyncio.sleep(0.5)
                else:
                    logger.error("[SupabaseClient] fetch_one failed: %s", e, exc_info=True)
                    raise
        raise RuntimeError("Supabase query failed")

    @classmethod
    async def fetch_val(cls, query: str, *args) -> Any:
        """Executes a query and returns a single value with auto-reconnect."""
        for attempt in range(2):
            try:
                pool = await cls.get_pool()
                async with pool.acquire() as conn:
                    return await conn.fetchval(query, *args)
            except Exception as e:
                if attempt == 0:
                    cls._pool = None
                    await asyncio.sleep(0.5)
                else:
                    logger.error("[SupabaseClient] fetch_val failed: %s", e, exc_info=True)
                    raise
        raise RuntimeError("Supabase query failed")

    @classmethod
    async def execute(cls, query: str, *args) -> str:
        """Executes an INSERT, UPDATE or DELETE query."""
        pool = await cls.get_pool()
        async with pool.acquire() as conn:
            return await conn.execute(query, *args)

    @classmethod
    async def close(cls):
        if cls._pool:
            try:
                await cls._pool.close()
            except Exception:
                pass
            cls._pool = None
            cls._loop = None
            logger.info("[SupabaseClient] Supabase pool closed.")

supabase_db = SupabasePoolManager

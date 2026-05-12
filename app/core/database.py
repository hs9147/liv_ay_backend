"""
PostgreSQL async connection pool (asyncpg + pgvector).
Cloud SQL: DATABASE_URL=postgresql+asyncpg://user:pass@/dbname?host=/cloudsql/PROJ:REGION:INST
Plain TCP (dev): DATABASE_URL=postgresql+asyncpg://user:pass@127.0.0.1:5432/dbname

DATABASE_URL 미설정 시 pool=None, rag_service는 Firestore fallback 사용.
"""
import asyncpg
import logging
from app.core.config import get_settings

logger = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None

_INIT_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS rag_chunks (
    id         SERIAL PRIMARY KEY,
    content_id TEXT        NOT NULL,
    chunk_id   TEXT        NOT NULL,
    chunk_type TEXT        NOT NULL,
    text       TEXT        NOT NULL,
    embedding  vector(768) NOT NULL,
    UNIQUE (content_id, chunk_id)
);

CREATE INDEX IF NOT EXISTS rag_chunks_content_idx
    ON rag_chunks (content_id);

CREATE INDEX IF NOT EXISTS rag_chunks_embedding_idx
    ON rag_chunks USING ivfflat (embedding vector_cosine_ops)
    WITH (lists = 100);
"""


async def init_db() -> None:
    global _pool
    settings = get_settings()
    if not settings.database_url:
        logger.warning("DATABASE_URL not set — pgvector RAG disabled (Firestore fallback active)")
        return
    dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    _pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=5)
    async with _pool.acquire() as conn:
        await conn.execute(_INIT_SQL)
    logger.info("PostgreSQL pool initialized, rag_chunks table ensured")


async def close_db() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool | None:
    return _pool

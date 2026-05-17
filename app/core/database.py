"""Database module — pgvector removed in v1.6. RAG now uses Supabase."""
import logging

logger = logging.getLogger(__name__)


async def init_db() -> None:
    logger.info("pgvector removed — RAG uses Supabase (no DB init needed)")


async def close_db() -> None:
    pass


def get_pool():
    return None

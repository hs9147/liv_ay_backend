import logging
from typing import Optional

logger = logging.getLogger(__name__)

_client = None
_initialized = False


def get_supabase():
    global _client, _initialized
    if _initialized:
        return _client
    _initialized = True
    try:
        from app.core.config import get_settings
        s = get_settings()
        if not s.supabase_url or not s.supabase_key:
            logger.info("Supabase not configured — vector search disabled")
            return None
        from supabase import create_client
        _client = create_client(s.supabase_url, s.supabase_key)
        logger.info("Supabase client initialized")
    except Exception as e:
        logger.warning(f"Supabase init failed: {e}")
    return _client

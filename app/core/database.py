"""Postgres 연결 풀 — 벡터 저장소(RAG)용.

Supabase와 GCP VM Postgres를 같은 코드로 다루기 위한 계층이다. Supabase도
직접 Postgres 접속(DSN)을 제공하므로, PostgREST를 거치지 않으면 두 환경이
드라이버 수준에서 동일해진다.

POSTGRES_DSN이 없으면 풀을 만들지 않는다. 그 경우 벡터 저장소는 기존 Supabase
클라이언트 경로로 동작한다(app/shared/vector_store.py) — 전환 중 롤백 가능하도록
두 경로를 함께 둔다.

**Cloud Run에서 외부 IP 없는 VM에 붙으려면 배포에 VPC 이그레스가 필요하다.**
설정이 없으면 연결이 타임아웃까지 매달린다 — docs/operations-checklist.md 참고.
"""
import logging
from typing import Optional

logger = logging.getLogger(__name__)

_pool = None
_init_failed = False


async def init_db() -> None:
    """앱 기동 시 1회. DSN이 없으면 조용히 넘어간다(Supabase 경로 사용)."""
    global _pool, _init_failed
    if _pool is not None:
        return
    from app.core.config import get_settings
    dsn = get_settings().postgres_dsn
    if not dsn:
        logger.info("POSTGRES_DSN not set — vector store uses Supabase client")
        return
    try:
        import asyncpg
        _pool = await asyncpg.create_pool(
            dsn,
            min_size=0,          # min-instances=0이라 유휴 인스턴스가 커넥션을 붙들 이유가 없다
            max_size=5,
            command_timeout=10,
            # 연결 자체가 매달리면 요청 타임아웃(60s)을 다 먹는다. VPC 설정 누락은
            # 조용한 지연이 아니라 빠른 실패로 드러나야 한다.
            timeout=5,
        )
        logger.info("Postgres pool created")
    except Exception:
        _init_failed = True
        logger.error("Postgres pool creation failed", exc_info=True)


async def close_db() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool():
    """풀이 없으면 None. 호출부는 None을 Supabase 경로 신호로 쓴다."""
    return _pool


def dsn_configured() -> bool:
    """DSN이 설정됐는지. 풀 생성 실패와 미설정을 구분하기 위해 쓴다 —
    DSN을 넣었는데 풀이 없으면 조용히 Supabase로 새는 대신 드러내야 한다."""
    from app.core.config import get_settings
    return bool(get_settings().postgres_dsn)

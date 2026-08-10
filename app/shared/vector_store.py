"""scene_embeddings 접근 계층 — Supabase(PostgREST)와 Postgres(asyncpg) 양쪽.

호출부가 `sb.table(...).eq(...).execute()` 같은 PostgREST 표현을 직접 쓰면 저장소를
바꿀 수 없다. 실제로 쓰는 연산만 추려 여기로 모으고, 구현을 두 벌 둔다.

**범위는 scene_embeddings 하나다.** studio_scene_nodes·studio_rag는 아직
Supabase에 남는다 — node_graph_service가 동기 메서드로 그 테이블을 쓰는데,
asyncpg는 async 전용이라 그쪽을 async로 바꾸는 것이 선행돼야 한다. 테이블 하나가
두 저장소로 갈리는 것보다, 테이블 단위로 통째로 옮기는 편이 안전하다.

선택 규칙은 하나다 — **POSTGRES_DSN이 있으면 Postgres, 없으면 Supabase.**
DSN을 넣었는데 풀이 없으면(연결 실패) Supabase로 조용히 새지 않고 실패를 드러낸다.
설정 실수가 "느려졌네"가 아니라 "안 되네"로 보여야 원인을 찾을 수 있다.

컬럼 정의는 supabase_migrations/*.sql이 원천이다. GCP VM에도 같은 파일을 그대로
적용하면 된다(pgvector 확장 포함).
"""
import logging
from typing import Optional, Protocol

logger = logging.getLogger(__name__)


class VectorStore(Protocol):
    # ── scene_embeddings (게임 자유 플레이 RAG) ──
    async def upsert_scene_embeddings(self, rows: list[dict]) -> int: ...
    async def delete_scene_embeddings(self, content_id: str) -> None: ...
    async def match_scene_embeddings(
        self, content_id: str, embedding: list[float], top_k: int,
    ) -> list[dict]: ...


# ── Supabase (PostgREST) ─────────────────────────────────────────


class SupabaseVectorStore:
    """기존 경로. 호출 형태를 그대로 옮겨 담아 동작 변화가 없도록 한다."""

    def __init__(self, sb):
        self.sb = sb

    async def upsert_scene_embeddings(self, rows: list[dict]) -> int:
        resp = (
            self.sb.table("scene_embeddings")
            .upsert(rows, on_conflict="content_id,scene_id")
            .execute()
        )
        return len(resp.data or [])

    async def delete_scene_embeddings(self, content_id: str) -> None:
        self.sb.table("scene_embeddings").delete().eq("content_id", content_id).execute()

    async def match_scene_embeddings(
        self, content_id: str, embedding: list[float], top_k: int,
    ) -> list[dict]:
        resp = self.sb.rpc("match_scene_embeddings", {
            "query_embedding": embedding,
            "match_count": top_k,
            "filter_content_id": content_id,
        }).execute()
        return resp.data or []



# ── Postgres (asyncpg) ───────────────────────────────────────────


def _vec(embedding: Optional[list[float]]) -> Optional[str]:
    """pgvector 리터럴. asyncpg는 vector 타입을 모르므로 문자열로 넘기고
    SQL에서 ::vector로 캐스팅한다."""
    if not embedding:
        return None
    return "[" + ",".join(repr(float(x)) for x in embedding) + "]"


class PostgresVectorStore:
    """asyncpg 직결. Supabase 직접 접속 DSN과 GCP VM 내부 IP 모두 같은 코드로 쓴다."""

    def __init__(self, pool):
        self.pool = pool

    async def upsert_scene_embeddings(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        async with self.pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO scene_embeddings (content_id, scene_id, embedding)
                VALUES ($1, $2, $3::vector)
                ON CONFLICT (content_id, scene_id)
                DO UPDATE SET embedding = EXCLUDED.embedding
                """,
                [(r["content_id"], r["scene_id"], _vec(r["embedding"])) for r in rows],
            )
        return len(rows)

    async def delete_scene_embeddings(self, content_id: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM scene_embeddings WHERE content_id = $1", content_id,
            )

    async def match_scene_embeddings(
        self, content_id: str, embedding: list[float], top_k: int,
    ) -> list[dict]:
        # migration 003의 match_scene_embeddings와 같은 결과(scene_id, similarity).
        # 함수를 호출하지 않고 쿼리를 직접 두는 이유는, VM에 함수를 따로 만들지
        # 않아도 되게 하려는 것이다 — 테이블과 확장만 있으면 동작한다.
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT scene_id, 1 - (embedding <=> $2::vector) AS similarity
                FROM scene_embeddings
                WHERE content_id = $1
                ORDER BY embedding <=> $2::vector
                LIMIT $3
                """,
                content_id, _vec(embedding), top_k,
            )
        return [dict(r) for r in rows]



# ── 선택 ─────────────────────────────────────────────────────────


def get_vector_store() -> Optional[VectorStore]:
    """DSN이 있으면 Postgres, 없으면 Supabase. 둘 다 없으면 None(벡터 검색 비활성).

    DSN이 설정됐는데 풀이 없으면 None을 준다 — Supabase로 폴백하지 않는다.
    설정 실수가 다른 저장소로 조용히 새면 데이터가 두 곳에 갈린다."""
    from app.core.database import dsn_configured, get_pool

    pool = get_pool()
    if pool is not None:
        return PostgresVectorStore(pool)
    if dsn_configured():
        logger.error("POSTGRES_DSN set but pool is unavailable — vector store disabled")
        return None

    from app.core.supabase_client import get_supabase
    sb = get_supabase()
    return SupabaseVectorStore(sb) if sb else None


def active_backend() -> str:
    """지금 어느 저장소가 벡터 검색을 처리하는지. 계측 로그에 실어
    Supabase↔Postgres 지연을 같은 기준으로 비교하기 위한 것이다."""
    from app.core.database import dsn_configured, get_pool

    if get_pool() is not None:
        return "postgres"
    if dsn_configured():
        return "unavailable"
    from app.core.supabase_client import get_supabase
    return "supabase" if get_supabase() else "none"

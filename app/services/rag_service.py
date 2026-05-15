"""
RAG (Retrieval-Augmented Generation) 서비스
- 콘텐츠를 청크로 분할 후 Vertex AI 텍스트 임베딩 생성 (임베딩 생성 역할만)
- 벡터 저장/검색: pgvector (PGVECTOR_URL 및 필요시 API 환경변수 추가)
- Key: 사건들 중 하나의 사건 발생 조건, 현재 상태 항목들 중 일부로 구성
- Chunk: 각 사건을 이루는 콘텐츠의 context text 원본 부분
- 전체 context는 firebase storage에 저장, metadata는 firestore에 저장
"""
import math
import asyncio
import logging
from functools import partial
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "text-multilingual-embedding-002"

# ── 유틸 ───────────────────────────────────────────────────

def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


async def _embed(texts: list[str]) -> list[list[float]] | None:
    """Vertex AI text-multilingual-embedding-002 호출. 실패 시 None."""
    try:
        from vertexai.language_models import TextEmbeddingModel
        from app.services.vertex_ai_service import _ensure_vertexai_init
        _ensure_vertexai_init()
        loop = asyncio.get_event_loop()
        model = TextEmbeddingModel.from_pretrained(EMBEDDING_MODEL)
        results = await loop.run_in_executor(
            None,
            partial(model.get_embeddings, [t[:2000] for t in texts]),
        )
        return [r.values for r in results]
    except Exception as e:
        logger.warning(f"RAG embedding failed ({type(e).__name__}): {e}")
        return None


def _vec_to_str(vec: list[float]) -> str:
    """Python list -> PostgreSQL vector literal string."""
    return "[" + ",".join(str(v) for v in vec) + "]"


# ── 청크 빌더 ───────────────────────────────────────────

def _build_chunks(priv_data: dict) -> list[dict]:
    chunks: list[dict] = []


# ── 서비스 ────────────────────────────────────────────────────

class RagService:
    def __init__(self, db: Client):
        self.db = db

    def _firestore_ref(self, content_id: str):
        return self.db.collection("rag_chunks").document(content_id)

    async def index_content(self, content_id: str, priv_data: dict) -> None:
        """청크 임베딩 생성 후 pgvector 저장 (DATABASE_URL 미설정 시 Firestore fallback)."""
        chunks = _build_chunks(priv_data)
        if not chunks:
            return

        embeddings = await _embed([c["text"] for c in chunks])
        if embeddings is None:
            return

        for chunk, emb in zip(chunks, embeddings):
            chunk["embedding"] = emb

        from app.core.database import get_pool
        pool = get_pool()

        if pool is None:
            self._firestore_ref(content_id).set({"content_id": content_id, "chunks": chunks})
            logger.info(f"RAG (Firestore fallback): {len(chunks)} chunks indexed for {content_id}")
            return

        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM rag_chunks WHERE content_id = $1", content_id)
            await conn.executemany(
                """
                INSERT INTO rag_chunks (content_id, chunk_id, chunk_type, text, embedding)
                VALUES ($1, $2, $3, $4, $5::vector)
                """,
                [
                    (content_id, c["id"], c["type"], c["text"], _vec_to_str(c["embedding"]))
                    for c in chunks
                ],
            )
        logger.info(f"RAG (pgvector): {len(chunks)} chunks indexed for {content_id}")

    async def retrieve_relevant(
        self,
        content_id: str,
        query_text: str,
        completed_event_ids: set | None = None,
    ) -> list[dict] | None:
        """
        해당 키의 청크 반환.
        """
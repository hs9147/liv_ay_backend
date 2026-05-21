"""
RAG (Retrieval-Augmented Generation) 서비스
- 사건(event)을 ID Key로, 사건을 이루는 Context를 Chunk 단위로 저장/검색
- 벡터 저장/검색: Supabase (pgvector) only
- 임베딩: Vertex AI text-multilingual-embedding-002
"""
import asyncio
import logging
from functools import partial
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "text-multilingual-embedding-002"
TOP_K = 5


async def _embed(texts: list[str]) -> list[list[float]] | None:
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


def _get_supabase():
    try:
        from supabase import create_client
        from app.core.config import get_settings
        settings = get_settings()
        if not settings.supabase_url or not settings.supabase_key:
            return None
        return create_client(settings.supabase_url, settings.supabase_key)
    except ImportError:
        logger.warning("supabase package not installed")
        return None
    except Exception as e:
        logger.warning(f"Supabase client init failed: {e}")
        return None


# ── 청크 빌더 ───────────────────────────────────────────
# RAG는 사건을 ID Key로, 사건을 이루는 Context를 Chunk 단위로 한다.

def _build_chunks(priv_data: dict) -> list[dict]:
    chunks: list[dict] = []

    for event in priv_data.get("events", []):
        event_id = event.get("event_id", "")
        if not event_id:
            continue
        name = event.get("name", "")
        desc = event.get("description", "")
        trigger = event.get("trigger_hint", "")
        req_chars = event.get("required_characters", [])
        priority = event.get("priority", 1)

        parts = [f"[사건: {name}]"]
        if trigger:
            parts.append(f"발생조건: {trigger}")
        parts.append(f"설명: {desc}")
        if req_chars:
            parts.append(f"필수등장인물: {', '.join(req_chars)}")
        parts.append(f"우선도: {priority}")

        chunks.append({
            "id": event_id,
            "type": "event",
            "event_id": event_id,
            "text": "\n".join(parts),
        })

    return chunks


# ── 서비스 ────────────────────────────────────────────────────

class RagService:
    def __init__(self, db: Client):
        self.db = db

    async def index_content(self, content_id: str, priv_data: dict) -> None:
        """사건 청크 임베딩 생성 후 Supabase 저장."""
        chunks = _build_chunks(priv_data)
        if not chunks:
            return

        embeddings = await _embed([c["text"] for c in chunks])
        if embeddings is None:
            return

        for chunk, emb in zip(chunks, embeddings):
            chunk["embedding"] = emb

        supabase = _get_supabase()
        if supabase is None:
            logger.warning(f"RAG index skipped (Supabase unavailable) for {content_id}")
            return

        try:
            supabase.table("rag_chunks").delete().eq("content_id", content_id).execute()
            rows = [
                {
                    "content_id": content_id,
                    "chunk_id": c["id"],
                    "chunk_type": c["type"],
                    "event_id": c["event_id"],
                    "text": c["text"],
                    "embedding": c["embedding"],
                }
                for c in chunks
            ]
            supabase.table("rag_chunks").insert(rows).execute()
            logger.info(f"RAG (Supabase): {len(chunks)} event chunks indexed for {content_id}")
        except Exception as e:
            logger.error(f"Supabase RAG index failed: {e}")

    async def retrieve_relevant(
        self,
        content_id: str,
        query_text: str,
        completed_event_ids: set | None = None,
    ) -> list[dict] | None:
        """쿼리와 가장 관련성 높은 사건 청크 TOP_K개 반환. 완료된 사건은 제외."""
        query_embs = await _embed([query_text])
        if not query_embs:
            return None
        qv = query_embs[0]

        supabase = _get_supabase()
        if supabase is None:
            return None

        try:
            excluded = list(completed_event_ids or set())
            result = supabase.rpc("match_rag_chunks", {
                "p_content_id": content_id,
                "query_embedding": qv,
                "match_count": TOP_K,
                "excluded_chunk_ids": excluded or None,
            }).execute()
            if result.data:
                return [
                    {
                        "id": r["chunk_id"],
                        "type": r["chunk_type"],
                        "event_id": r.get("event_id"),
                        "text": r["text"],
                    }
                    for r in result.data
                ]
        except Exception as e:
            logger.warning(f"Supabase RAG retrieve failed: {e}")

        return None

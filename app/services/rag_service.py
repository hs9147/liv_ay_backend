"""
RAG (Retrieval-Augmented Generation) 서비스
- 콘텐츠를 청크로 분할 후 Vertex AI 텍스트 임베딩 생성
- 벡터 저장/검색: Supabase (pgvector), Firestore fallback
- 청크 종류: world (세계관 텍스트), event (사건), character (캐릭터)
"""
import math
import asyncio
import logging
from functools import partial
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "text-multilingual-embedding-002"
WORLD_WINDOW = 1000
WORLD_STEP = 700
TOP_K = 5


# ── 유틸 ───────────────────────────────────────────────────

def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


def _parse_vector(v) -> list[float]:
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        return [float(x) for x in v.strip("[]").split(",") if x.strip()]
    return []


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

def _build_chunks(priv_data: dict) -> list[dict]:
    chunks: list[dict] = []

    # 세계관 청크: 슬라이딩 윈도우
    context = priv_data.get("context", "")
    if context:
        for i in range(0, len(context), WORLD_STEP):
            text = context[i:i + WORLD_WINDOW]
            if len(text) < 50:
                break
            chunks.append({"id": f"world_{i}", "type": "world", "text": text})

    # 사건 청크: 트리거 힌트가 검색 키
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
            "id": f"event_{event_id}",
            "type": "event",
            "event_id": event_id,
            "text": "\n".join(parts),
        })

    # 캐릭터 청크
    for char in priv_data.get("characters", []):
        char_id = char.get("character_id", "")
        if not char_id:
            continue
        static = char.get("static") or char.get("external", {})
        behavioral = char.get("behavioral") or {}
        name = static.get("name", char_id)

        parts = [f"[캐릭터: {name}]"]
        if static.get("personality"):
            parts.append(f"성격: {static['personality']}")
        if behavioral.get("background"):
            parts.append(f"배경: {behavioral['background']}")
        if behavioral.get("goals"):
            parts.append(f"목표: {behavioral['goals']}")
        if static.get("hidden"):
            parts.append(f"비밀: {static['hidden']}")

        chunks.append({"id": f"char_{char_id}", "type": "character", "text": "\n".join(parts)})

    return chunks


# ── 서비스 ────────────────────────────────────────────────────

class RagService:
    def __init__(self, db: Client):
        self.db = db

    def _firestore_ref(self, content_id: str):
        return self.db.collection("rag_chunks").document(content_id)

    async def index_content(self, content_id: str, priv_data: dict) -> None:
        """청크 임베딩 생성 후 Supabase 저장 (미설정 시 Firestore fallback)."""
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
            self._firestore_ref(content_id).set({
                "content_id": content_id,
                "chunks": [{k: v for k, v in c.items() if k != "embedding"} | {"embedding": c["embedding"]}
                           for c in chunks],
            })
            logger.info(f"RAG (Firestore fallback): {len(chunks)} chunks indexed for {content_id}")
            return

        try:
            supabase.table("rag_chunks").delete().eq("content_id", content_id).execute()
            rows = [
                {
                    "content_id": content_id,
                    "chunk_id": c["id"],
                    "chunk_type": c["type"],
                    "event_id": c.get("event_id"),
                    "text": c["text"],
                    "embedding": c["embedding"],
                }
                for c in chunks
            ]
            supabase.table("rag_chunks").insert(rows).execute()
            logger.info(f"RAG (Supabase): {len(chunks)} chunks indexed for {content_id}")
        except Exception as e:
            logger.error(f"Supabase RAG index failed: {e}")

    async def retrieve_relevant(
        self,
        content_id: str,
        query_text: str,
        completed_event_ids: set | None = None,
    ) -> list[dict] | None:
        """쿼리와 가장 관련성 높은 청크 TOP_K개 반환. 완료된 사건 청크는 제외."""
        query_embs = await _embed([query_text])
        if not query_embs:
            return None
        qv = query_embs[0]

        supabase = _get_supabase()
        if supabase is not None:
            try:
                # Supabase RPC 벡터 검색 (match_rag_chunks SQL function 필요)
                excluded = [f"event_{eid}" for eid in (completed_event_ids or set())]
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
            except Exception:
                pass  # RPC 미설정 시 Python cosine fallback

            try:
                all_data = supabase.table("rag_chunks").select(
                    "chunk_id,chunk_type,event_id,text,embedding"
                ).eq("content_id", content_id).execute()

                excluded_ids = {f"event_{eid}" for eid in (completed_event_ids or set())}
                scored = []
                for row in (all_data.data or []):
                    if row.get("chunk_id") in excluded_ids:
                        continue
                    emb = _parse_vector(row.get("embedding", []))
                    if emb:
                        scored.append((_cosine(qv, emb), row))
                scored.sort(key=lambda x: x[0], reverse=True)
                return [
                    {"id": r["chunk_id"], "type": r["chunk_type"], "event_id": r.get("event_id"), "text": r["text"]}
                    for _, r in scored[:TOP_K]
                ]
            except Exception as e:
                logger.warning(f"Supabase RAG retrieve failed: {e}")

        # Firestore fallback
        try:
            doc = self._firestore_ref(content_id).get()
            if not doc.exists:
                return None
            chunks = doc.to_dict().get("chunks", [])
            excluded_ids = {f"event_{eid}" for eid in (completed_event_ids or set())}
            scored = []
            for c in chunks:
                if c.get("id") in excluded_ids:
                    continue
                emb = c.get("embedding", [])
                if emb:
                    scored.append((_cosine(qv, emb), c))
            scored.sort(key=lambda x: x[0], reverse=True)
            return [
                {"id": c["id"], "type": c["type"], "event_id": c.get("event_id"), "text": c["text"]}
                for _, c in scored[:TOP_K]
            ]
        except Exception as e:
            logger.warning(f"Firestore RAG retrieve failed: {e}")
            return None

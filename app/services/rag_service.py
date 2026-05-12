"""
RAG (Retrieval-Augmented Generation) 서비스
- 콘텐츠를 청크로 분할 후 Vertex AI 텍스트 임베딩 저장
- 게임 턴마다 현재 상황과 유사한 청크 검색 (코사인 유사도)
- vertexai 미설치 또는 호출 실패 시 None 반환 → 호출자에서 전체 콘텍스트 폴백

[청크 종류]
  world_intro     : context 첫 800자 (항상 포함)
  world_detail_N  : context 이후 세그먼트 (RAG 검색)
  char_{id}       : 캐릭터 설명 청크 (RAG 검색)
  event_{id}      : 사건 설명 청크 (RAG 검색, 완료 사건 제외)
"""
import math
import asyncio
import logging
from functools import partial
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "text-multilingual-embedding-002"
WORLD_CHUNK_SIZE = 800
TOP_K = 6
SIM_THRESHOLD = 0.68


# ── 유틸 ────────────────────────────────────────────────────────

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


# ── 청크 빌더 ───────────────────────────────────────────────

def _build_chunks(priv_data: dict) -> list[dict]:
    chunks: list[dict] = []

    context = priv_data.get("context", "")
    for i in range(0, max(len(context), 1), WORLD_CHUNK_SIZE):
        seg = context[i:i + WORLD_CHUNK_SIZE]
        cid = "world_intro" if i == 0 else f"world_detail_{i // WORLD_CHUNK_SIZE}"
        chunks.append({"id": cid, "type": "world", "text": seg, "embedding": []})

    for char in priv_data.get("characters", []):
        ext = char.get("external", {})
        intr = char.get("internal", {})
        text = (
            f"캐릭터 {ext.get('name')}: "
            f"성격={intr.get('personality', '')} "
            f"말투={intr.get('speech_style', '')} "
            f"목적={intr.get('purpose', '')} "
            f"가치관={intr.get('values', '')} "
            f"외모={intr.get('appearance', '')} "
            f"비밀={intr.get('hidden', '')}"
        )
        chunks.append({
            "id": f"char_{char.get('character_id')}",
            "type": "char",
            "character_id": char.get("character_id"),
            "text": text,
            "embedding": [],
        })

    for event in priv_data.get("events", []):
        text = (
            f"사건 {event.get('name')}: "
            f"{event.get('description', '')} "
            f"트리거={event.get('trigger_hint', '')}"
        )
        chunks.append({
            "id": f"event_{event.get('event_id')}",
            "type": "event",
            "event_id": event.get("event_id"),
            "text": text,
            "embedding": [],
        })

    return chunks


# ── 서비스 ────────────────────────────────────────────────────────

class RagService:
    def __init__(self, db: Client):
        self.db = db

    def _ref(self, content_id: str):
        return self.db.collection("rag_chunks").document(content_id)

    async def index_content(self, content_id: str, priv_data: dict) -> None:
        """콘텐츠 청크 임베딩 생성 및 Firestore 저장."""
        chunks = _build_chunks(priv_data)
        if not chunks:
            return

        embeddings = await _embed([c["text"] for c in chunks])
        if embeddings is None:
            return

        for chunk, emb in zip(chunks, embeddings):
            chunk["embedding"] = emb

        self._ref(content_id).set({"content_id": content_id, "chunks": chunks})
        logger.info(f"RAG: {len(chunks)} chunks indexed for {content_id}")

    async def retrieve_relevant(
        self,
        content_id: str,
        query_text: str,
        top_k: int = TOP_K,
        completed_event_ids: set | None = None,
    ) -> list[dict] | None:
        """
        쿼리 텍스트와 유사한 청크 반환.
        - world_intro는 항상 포함
        - 완료된 사건 청크는 제외
        - 실패 시 None 반환 → 호출자가 전체 콘텍스트 폴백 사용
        """
        doc = self._ref(content_id).get()
        if not doc.exists:
            return None

        all_chunks = doc.to_dict().get("chunks", [])
        if not all_chunks:
            return None

        always = [c for c in all_chunks if c.get("id") == "world_intro"]
        candidates = [c for c in all_chunks if c.get("id") != "world_intro"]

        if completed_event_ids:
            candidates = [
                c for c in candidates
                if not (c.get("type") == "event" and c.get("event_id") in completed_event_ids)
            ]

        if not candidates:
            return always or None

        q_embs = await _embed([query_text])
        if q_embs is None:
            return None

        q = q_embs[0]
        scored = [
            (c, _cosine(q, c.get("embedding", [])))
            for c in candidates
            if c.get("embedding")
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        selected = [c for c, sim in scored[:top_k] if sim >= SIM_THRESHOLD]

        result = always + selected
        return result if result else None

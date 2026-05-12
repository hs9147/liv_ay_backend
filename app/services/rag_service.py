"""
RAG (Retrieval-Augmented Generation) 서비스
- 콘텐츠를 청크로 분할 후 Vertex AI 텍스트 임베딩 생성 (임베딩 생성 역할만)
- 벡터 저장/검색: pgvector (DATABASE_URL 설정 시) / Firestore fallback
- 타입별 Top-K: char≤2, event≤3, world_detail≤3, 합계≤8
- world_intro는 항상 포함 (Top-K 외)

[청크 종류]
  world_intro     : context 첫 800자 (항상 포함)
  world_detail_N  : context 이후 세그먼트 (RAG 검색)
  char_{id}       : 캐릭터 설명 청크 (RAG 검색) — forbidden 포함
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
SIM_THRESHOLD = 0.68

# 타입별 Top-K 예산
TOP_K_CHAR  = 2
TOP_K_EVENT = 3
TOP_K_WORLD = 3   # world_detail만 해당, world_intro는 항상 포함
TOP_K_TOTAL = 8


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


def _apply_type_aware_topk(candidates: list[dict]) -> list[dict]:
    """
    타입별 예산 적용 후 선택.
    candidates: SIM_THRESHOLD 이상, _sim 기준 내림차순 정렬 상태.
    """
    budgets = {"char": TOP_K_CHAR, "event": TOP_K_EVENT, "world": TOP_K_WORLD}
    counts: dict[str, int] = {"char": 0, "event": 0, "world": 0}
    total = 0
    selected: list[dict] = []
    for c in candidates:
        t = c.get("type", "")
        if t not in budgets:
            continue
        if counts[t] >= budgets[t]:
            continue
        if total >= TOP_K_TOTAL:
            break
        selected.append(c)
        counts[t] += 1
        total += 1
    return selected


def _vec_to_str(vec: list[float]) -> str:
    """Python list -> PostgreSQL vector literal string."""
    return "[" + ",".join(str(v) for v in vec) + "]"


# ── 청크 빌더 ───────────────────────────────────────────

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
            f"가치관={intr.get('values', '')} "
            f"절대금지={intr.get('forbidden', '')} "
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
        쿼리 텍스트와 유사한 청크 반환.
        - world_intro는 항상 포함 (Top-K 외)
        - 타입별 Top-K 예산: char≤2, event≤3, world_detail≤3, 합계≤8
        - 완료된 사건 청크 제외
        - 실패 시 None → 호출자가 전체 콘텍스트 폰백 사용
        """
        from app.core.database import get_pool
        pool = get_pool()

        if pool is None:
            return await self._retrieve_firestore(content_id, query_text, completed_event_ids)

        q_embs = await _embed([query_text])
        if q_embs is None:
            return None
        q_vec_str = _vec_to_str(q_embs[0])

        async with pool.acquire() as conn:
            world_intro_row = await conn.fetchrow(
                "SELECT text FROM rag_chunks WHERE content_id = $1 AND chunk_id = 'world_intro'",
                content_id,
            )
            if world_intro_row is None:
                return None

            rows = await conn.fetch(
                """
                SELECT chunk_id, chunk_type, text,
                       (embedding <=> $2::vector) AS dist
                FROM rag_chunks
                WHERE content_id = $1
                  AND chunk_id   != 'world_intro'
                ORDER BY dist ASC
                LIMIT 50
                """,
                content_id,
                q_vec_str,
            )

        always = [{"type": "world", "id": "world_intro", "text": world_intro_row["text"]}]

        completed = completed_event_ids or set()
        candidates: list[dict] = []
        for r in rows:
            sim = 1.0 - float(r["dist"])
            if sim < SIM_THRESHOLD:
                continue
            if r["chunk_type"] == "event":
                event_id = r["chunk_id"][len("event_"):]
                if event_id in completed:
                    continue
            candidates.append({
                "type": r["chunk_type"],
                "id": r["chunk_id"],
                "text": r["text"],
                "_sim": sim,
            })

        selected = _apply_type_aware_topk(candidates)
        result = always + selected
        return result if result else None

    async def _retrieve_firestore(
        self,
        content_id: str,
        query_text: str,
        completed_event_ids: set | None = None,
    ) -> list[dict] | None:
        """Firestore fallback 검색 (pgvector 미사용 시)."""
        doc = self._firestore_ref(content_id).get()
        if not doc.exists:
            return None

        all_chunks = doc.to_dict().get("chunks", [])
        if not all_chunks:
            return None

        always = [c for c in all_chunks if c.get("id") == "world_intro"]
        candidates = [c for c in all_chunks if c.get("id") != "world_intro"]

        completed = completed_event_ids or set()
        if completed:
            candidates = [
                c for c in candidates
                if not (c.get("type") == "event" and c.get("event_id") in completed)
            ]

        if not candidates:
            return always or None

        q_embs = await _embed([query_text])
        if q_embs is None:
            return None

        q = q_embs[0]
        scored = [
            (c, _cosine(q, c.get("embedding", [])))
            for c in candidates if c.get("embedding")
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        above_threshold = [
            {**c, "_sim": sim} for c, sim in scored if sim >= SIM_THRESHOLD
        ]
        selected = _apply_type_aware_topk(above_threshold)
        result = always + selected
        return result if result else None

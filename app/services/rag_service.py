"""
RAG (Retrieval-Augmented Generation) 서비스
- 사건(event)을 ID Key로, 사건을 이루는 Context를 Chunk 단위로 저장
- 벡터 저장: Supabase (pgvector)
- 검색: 가능한 사건 목록 기반 AI 일치율 가중치 (pgvector 코사인 검색 대체)
- 임베딩: Vertex AI text-multilingual-embedding-002
"""
import asyncio
import json
import logging
import re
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

def _event_to_chunk_text(event: dict) -> str:
    """사건 정보를 청크 텍스트로 변환."""
    name = event.get("name", "")
    desc = event.get("description", "")
    triggers = event.get("triggers", {})
    req_chars = event.get("required_characters", [])
    priority = event.get("priority", 1)

    parts = [f"[사건: {name}]"]
    for r in triggers.get("event_results", []):
        result_text = r.get("result", "")
        if result_text:
            parts.append(f"선행사건결과: {r.get('event_name', r.get('event_id', ''))} "
                         f"단계{r.get('stage', '')}→{result_text}")
    parts.append(f"설명: {desc}")
    if req_chars:
        parts.append(f"필수등장인물: {', '.join(req_chars)}")
    if triggers.get("current_time"):
        parts.append(f"발생시간: {triggers['current_time']}")
    for loc in triggers.get("character_locations", []):
        parts.append(f"위치조건: {loc.get('character_name')}={loc.get('location_keyword')}")
    parts.append(f"우선도: {priority}")
    return "\n".join(parts)


def _build_chunks(priv_data: dict) -> list[dict]:
    chunks: list[dict] = []
    for event in priv_data.get("events", []):
        event_id = event.get("event_id", "")
        if not event_id:
            continue
        chunks.append({
            "id": event_id,
            "type": "event",
            "event_id": event_id,
            "text": _event_to_chunk_text(event),
        })
    return chunks


async def _ai_judge_match_rates(
    possible_events: list[dict],
    world_state: dict,
    char_states: dict,
) -> dict[str, float]:
    """가능한 사건의 event_results/character_locations/current_time 조건에 대해
    AI가 현재 상태와의 일치율(0.0-1.0)을 판단."""
    events_state = world_state.get("events", {})
    current_time = world_state.get("current_time", {})
    current_site = world_state.get("current_site", {}) if isinstance(world_state.get("current_site"), dict) else {}

    eval_items = []
    for event in possible_events:
        triggers = event.get("triggers", {})
        conditions: dict = {}
        if triggers.get("event_results"):
            conditions["event_results"] = triggers["event_results"]
        if triggers.get("character_locations"):
            conditions["character_locations"] = triggers["character_locations"]
        if triggers.get("current_time"):
            conditions["required_time"] = triggers["current_time"]
        if conditions:
            eval_items.append({"event_id": event["event_id"], "conditions": conditions})

    if not eval_items:
        return {e["event_id"]: 1.0 for e in possible_events}

    event_results_ctx = {}
    for eid, ev_state in events_state.items():
        summaries = ev_state.get("stage_summaries", [])
        if summaries or ev_state.get("stage", 0) > 0:
            event_results_ctx[eid] = {
                "stage": ev_state.get("stage", 0),
                "last_summary": summaries[-1][:200] if summaries else "",
            }

    system = (
        "당신은 게임 엔진입니다. 사건 발생조건과 현재 게임 상태를 비교하여 "
        "일치율을 0.0-1.0으로 판단합니다. "
        "조건이 없으면 1.0, 완전 불일치면 0.0, 부분 일치는 중간값. "
        "반드시 JSON만 반환하세요."
    )
    char_locations = {
        name: s.get("location", {})
        for name, s in char_states.items()
        if s.get("location")
    }
    user = (
        f"현재 상태:\n"
        f"- 시간: {current_time}\n"
        f"- 현재 위치: {current_site}\n"
        f"- 캐릭터 위치: {char_locations}\n"
        f"- 사건 진행 결과: {event_results_ctx}\n\n"
        f"판단할 사건 목록:\n{eval_items}\n\n"
        f'JSON 응답 형식: {{"evt_001": 0.8, "evt_002": 0.3}}'
    )

    try:
        from app.services.vertex_ai_service import VertexAIService
        ai = VertexAIService()
        raw = await ai.generate_summary(system + "\n\n" + user)
        m = re.search(r'\{[^{}]+\}', raw, re.DOTALL)
        if m:
            rates = json.loads(m.group())
            return {k: max(0.0, min(1.0, float(v))) for k, v in rates.items()}
    except Exception as e:
        logger.warning(f"AI match rate judgment failed: {e}")

    return {e["event_id"]: 1.0 for e in possible_events}


# ── 서비스 ────────────────────────────────────────────────────

class RagService:
    def __init__(self, db: Client):
        self.db = db

    # ── scene_chunks (v2.51) ─────────────────────────────────────────────
    # Supabase DDL (한 번만 실행):
    # CREATE TABLE scene_chunks (
    #   content_id TEXT, scene_id TEXT, event_id TEXT,
    #   event_stage FLOAT DEFAULT 0.0,
    #   offset INT DEFAULT 0, size INT DEFAULT 0,
    #   embedding VECTOR(768),
    #   PRIMARY KEY (content_id, scene_id)
    # );
    # CREATE INDEX ON scene_chunks(content_id, event_id);

    async def index_scene_chunks(self, content_id: str, scenes: list) -> None:
        """씬 원문 임베딩 생성 후 Supabase scene_chunks upsert."""
        if not scenes:
            return
        texts = [
            (s.text if hasattr(s, "text") else s.get("text", ""))[:2000]
            for s in scenes
        ]
        embeddings = await _embed(texts)
        if embeddings is None:
            logger.warning(f"Scene chunk embedding failed for {content_id}")
            return
        supabase = _get_supabase()
        if supabase is None:
            logger.warning(f"Scene chunk index skipped (Supabase unavailable) for {content_id}")
            return
        try:
            rows = []
            for scene, emb in zip(scenes, embeddings):
                sid = scene.scene_id if hasattr(scene, "scene_id") else scene.get("scene_id", "")
                eid = scene.event_id if hasattr(scene, "event_id") else scene.get("event_id", "")
                estage = scene.event_stage if hasattr(scene, "event_stage") else scene.get("event_stage", 0.0)
                offset = scene.offset if hasattr(scene, "offset") else scene.get("offset", 0)
                size = scene.size if hasattr(scene, "size") else scene.get("size", 0)
                rows.append({
                    "content_id": content_id,
                    "scene_id": sid,
                    "event_id": eid,
                    "event_stage": estage,
                    "offset": offset,
                    "size": size,
                    "embedding": emb,
                })
            supabase.table("scene_chunks").upsert(rows, on_conflict="content_id,scene_id").execute()
            logger.info(f"RAG (Supabase): {len(rows)} scene chunks indexed for {content_id}")
        except Exception as e:
            logger.error(f"Supabase scene_chunks index failed: {e}")

    async def fetch_scene_chunks(
        self,
        content_id: str,
        event_ids: list[str],
        current_stage: float,
        top_k: int = 3,
    ) -> list[dict]:
        """
        active/possible 사건의 씬 청크를 현재 stage와 근접한 순으로 반환.
        event_id별 top_k개, 전체 합산 최대 event_ids × top_k개.
        """
        if not event_ids or not content_id:
            return []
        supabase = _get_supabase()
        if supabase is None:
            return []
        try:
            resp = (
                supabase.table("scene_chunks")
                .select("scene_id,event_id,event_stage,offset,size")
                .eq("content_id", content_id)
                .in_("event_id", event_ids)
                .limit(len(event_ids) * top_k * 4)  # 충분히 가져온 후 Python에서 top-k
                .execute()
            )
            rows = resp.data or []
        except Exception as e:
            logger.warning(f"Supabase fetch_scene_chunks failed: {e}")
            return []

        # event_id별로 stage 거리 기준 상위 top_k 선택
        from collections import defaultdict
        grouped: dict[str, list] = defaultdict(list)
        for r in rows:
            grouped[r["event_id"]].append(r)
        result = []
        for eid, chunks in grouped.items():
            chunks.sort(key=lambda c: abs(c["event_stage"] - current_stage))
            for c in chunks[:top_k]:
                result.append({
                    "scene_id": c["scene_id"],
                    "event_id": c["event_id"],
                    "event_stage": c["event_stage"],
                    "offset": c["offset"],
                    "size": c["size"],
                })
        return result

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
            supabase.table("rag_chunks").upsert(rows, on_conflict="content_id,chunk_id").execute()
            logger.info(f"RAG (Supabase): {len(chunks)} event chunks indexed for {content_id}")
        except Exception as e:
            logger.error(f"Supabase RAG index failed: {e}")

    async def compute_event_weights(
        self,
        possible_event_ids: list[str],
        events: list[dict],
        world_state: dict,
        char_states: dict,
        active_event_ids: list[str] | None = None,
    ) -> list[dict]:
        """
        활성 사건(weight=1.0 우선) → 가능한 사건(AI 일치율, 임계값≥0.2) 순으로
        가중치(총합≤1.0)가 적용된 사건 청크 목록을 반환.

        세션 초기값: active_event_ids=[intro_id], possible_event_ids=[] → 도입부 1.0.
        """
        event_map = {e.get("event_id", ""): e for e in events}
        result: list[dict] = []
        accumulated = 0.0

        # 1. 활성 사건: priority 오름차순, weight=1.0 (budget 내)
        if active_event_ids:
            active_events = sorted(
                [event_map[eid] for eid in active_event_ids if eid in event_map],
                key=lambda e: e.get("priority", 1),
            )
            for event in active_events:
                remaining = 1.0 - accumulated
                if remaining <= 0:
                    break
                weight = min(1.0, remaining)
                result.append({
                    "event_id": event["event_id"],
                    "type": "event",
                    "weight": round(weight, 3),
                    "text": _event_to_chunk_text(event),
                })
                accumulated += weight

        # 2. 가능한 사건: AI 일치율 판단
        if not possible_event_ids or accumulated >= 1.0:
            return result

        possible_events = [event_map[eid] for eid in possible_event_ids if eid in event_map]
        if not possible_events:
            return result

        needs_ai = any(
            e.get("triggers", {}).get("event_results")
            or e.get("triggers", {}).get("character_locations")
            or e.get("triggers", {}).get("current_time")
            for e in possible_events
        )

        if needs_ai:
            match_rates = await _ai_judge_match_rates(possible_events, world_state, char_states)
        else:
            match_rates = {e["event_id"]: 1.0 for e in possible_events}

        for event in possible_events:
            eid = event["event_id"]
            rate = match_rates.get(eid, 0.0)
            if rate < 0.2:
                continue
            remaining = 1.0 - accumulated
            if remaining <= 0:
                break
            weight = min(rate, remaining)
            result.append({
                "event_id": eid,
                "type": "event",
                "weight": round(weight, 3),
                "text": _event_to_chunk_text(event),
            })
            accumulated += weight

        return result

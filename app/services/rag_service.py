"""
RAG (Retrieval-Augmented Generation) 서비스
- scene_chunks: Firestore 저장/조회
- compute_event_weights: active/possible 사건 가중치 계산
"""
import logging
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)


def _event_to_chunk_text(event: dict) -> str:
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


class RagService:
    def __init__(self, db: Client):
        self.db = db

    # ── scene_chunks (Firestore) ──────────────────────────────────────────
    # Collection: scene_chunks
    # Document ID: {content_id}__{scene_id}
    # Fields: content_id, scene_id, event_id, event_stage, offset, size

    async def index_scene_chunks(self, content_id: str, scenes: list) -> None:
        """씬 메타데이터를 Firestore scene_chunks 컬렉션에 upsert."""
        if not scenes:
            return
        col = self.db.collection("scene_chunks")
        batch = self.db.batch()
        count = 0
        for scene in scenes:
            sid = scene.scene_id if hasattr(scene, "scene_id") else scene.get("scene_id", "")
            eid = scene.event_id if hasattr(scene, "event_id") else scene.get("event_id", "")
            estage = scene.event_stage if hasattr(scene, "event_stage") else scene.get("event_stage", 0.0)
            offset = scene.offset if hasattr(scene, "offset") else scene.get("offset", 0)
            size = scene.size if hasattr(scene, "size") else scene.get("size", 0)
            doc_id = f"{content_id}__{sid}"
            batch.set(col.document(doc_id), {
                "content_id": content_id,
                "scene_id": sid,
                "event_id": eid,
                "event_stage": estage,
                "offset": offset,
                "size": size,
            })
            count += 1
            if count % 500 == 0:
                batch.commit()
                batch = self.db.batch()
        if count % 500 != 0:
            batch.commit()
        logger.info(f"RAG (Firestore): {count} scene chunks indexed for {content_id}")

    async def fetch_scene_chunks(
        self,
        content_id: str,
        event_ids: list[str],
        current_stage: float,
        top_k: int = 3,
    ) -> list[dict]:
        """
        active/possible 사건의 씬 청크를 현재 stage와 근접한 순으로 반환.
        event_id별 top_k개.
        """
        if not event_ids or not content_id:
            return []
        try:
            rows = []
            # Firestore in 쿼리 최대 30개 → 청크 처리
            for i in range(0, len(event_ids), 30):
                chunk_ids = event_ids[i:i + 30]
                docs = (
                    self.db.collection("scene_chunks")
                    .where("content_id", "==", content_id)
                    .where("event_id", "in", chunk_ids)
                    .stream()
                )
                for doc in docs:
                    rows.append(doc.to_dict())
        except Exception as e:
            logger.warning(f"Firestore fetch_scene_chunks failed: {e}")
            return []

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

    async def compute_event_weights(
        self,
        possible_event_ids: list[str],
        events: list[dict],
        world_state: dict,
        char_states: dict,
        active_event_ids: list[str] | None = None,
    ) -> list[dict]:
        """
        활성 사건(weight=1.0 우선) → 가능한 사건 순으로
        가중치(총합≤1.0)가 적용된 사건 청크 목록을 반환.
        """
        event_map = {e.get("event_id", ""): e for e in events}
        result: list[dict] = []
        accumulated = 0.0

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

        if not possible_event_ids or accumulated >= 1.0:
            return result

        possible_events = [event_map[eid] for eid in possible_event_ids if eid in event_map]
        for event in possible_events:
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

        return result

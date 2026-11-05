"""
RAG (Retrieval-Augmented Generation) 서비스
- scene_chunks: Firestore 저장/조회
- 향후 vector DB 연동 시 해당 서비스에 메서드 추가
"""
import logging
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

class RagService:
    def __init__(self, db: Client):
        self.db = db

    # ── scene_chunks (Firestore) ──────────────────────────────────────────
    # Collection: scene_chunks/{content_id}/scenes/{scene_id}
    # Fields: scene_id, event_id, event_stage, offset, size, character_titles

    async def index_scene_chunks(self, content_id: str, scenes: list) -> None:
        """씬 메타데이터를 Firestore scene_chunks 서브컬렉션에 upsert."""
        if not scenes:
            return
        col = self.db.collection("scene_chunks").document(content_id).collection("scenes")
        batch = self.db.batch()
        count = 0
        for scene in scenes:
            sid = scene.scene_id if hasattr(scene, "scene_id") else scene.get("scene_id", "")
            eid = scene.event_id if hasattr(scene, "event_id") else scene.get("event_id", "")
            estage = scene.event_stage if hasattr(scene, "event_stage") else scene.get("event_stage", 0.0)
            offset = scene.offset if hasattr(scene, "offset") else scene.get("offset", 0)
            size = scene.size if hasattr(scene, "size") else scene.get("size", 0)
            char_titles = scene.character_titles if hasattr(scene, "character_titles") else scene.get("character_titles", {})
            batch.set(col.document(sid), {
                "scene_id": sid,
                "event_id": eid,
                "event_stage": estage,
                "offset": offset,
                "size": size,
                "character_titles": char_titles or {},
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
        event_states: dict[str, dict],
    ) -> list[dict]:
        """
        활성 사건마다 자신의 현재 단계에 가장 가까운 anchor를 반환한다.
        직전 씬을 반복하거나 정체되면 다음 단계의 adjacent를 추가한다(최대 2개).
        """
        if not event_ids or not content_id:
            return []
        event_ids = list(dict.fromkeys(event_ids))
        col = self.db.collection("scene_chunks").document(content_id).collection("scenes")
        try:
            rows = []
            # Firestore in 쿼리 최대 30개 → 청크 처리
            for i in range(0, len(event_ids), 30):
                chunk_ids = event_ids[i:i + 30]
                docs = col.where("event_id", "in", chunk_ids).stream()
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
        for eid in event_ids:
            chunks = grouped[eid]
            if not chunks:
                continue
            state = event_states.get(eid, {})
            anchor_sid = state.get("last_scene_id")
            current_stage = float(state.get("stage", 1))
            closest = min(chunks, key=lambda c: (abs(c["event_stage"] - current_stage), c["event_stage"], c["scene_id"]))

            selected = [(closest, "anchor")]
            stuck = closest["scene_id"] == anchor_sid or state.get("stuck_count", 0) >= 1
            if stuck:
                remaining = [c for c in chunks if c["event_stage"] > closest["event_stage"]]
                if remaining:
                    adjacent = min(remaining, key=lambda c: (c["event_stage"], c["scene_id"]))
                    selected.append((adjacent, "adjacent"))

            for c, role in selected:
                chunk = {
                    "scene_id": c["scene_id"],
                    "event_id": c["event_id"],
                    "event_stage": c["event_stage"],
                    "offset": c["offset"],
                    "size": c["size"],
                    "character_titles": c.get("character_titles") or {},
                    "role": role,
                }
                if c["scene_id"] == anchor_sid and state.get("last_scene_position") is not None:
                    chunk["last_position"] = state["last_scene_position"]
                result.append(chunk)
        return result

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
        current_stage: float,
        last_scene_ids: dict[str, str] | None = None,
        force_advance_event_ids: set[str] | None = None,
        top_k: int = 2,
    ) -> list[dict]:
        """
        active/possible 사건의 씬 청크를 반환.
        event_id별로 직전에 참고한 씬(last_scene_ids)과 현재 stage에 인접한 top_k개 씬의 집합을 반환.
        force_advance_event_ids에 포함된 event_id는, 직전 참고 씬 대신 그 다음 단계의 씬을 기준으로 삼는다
        (같은 씬에서 전개가 정체될 때 다음 전개를 강제로 공급).
        """
        if not event_ids or not content_id:
            return []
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
        last_scene_ids = last_scene_ids or {}
        force_advance_event_ids = force_advance_event_ids or set()
        result = []
        for eid, chunks in grouped.items():
            selected = []
            anchor = None
            last_sid = last_scene_ids.get(eid)
            if last_sid:
                prev = next((c for c in chunks if c["scene_id"] == last_sid), None)
                if prev:
                    anchor = prev
                    if eid in force_advance_event_ids:
                        later = sorted(
                            (c for c in chunks if (c["event_stage"], c["offset"]) > (prev["event_stage"], prev["offset"])),
                            key=lambda c: (c["event_stage"], c["offset"]),
                        )
                        if later:
                            anchor = later[0]
            if anchor:
                selected.append(anchor)
            anchor_sid = anchor["scene_id"] if anchor else None
            remaining = [c for c in chunks if c["scene_id"] != anchor_sid]
            remaining.sort(key=lambda c: abs(c["event_stage"] - current_stage))
            selected.extend(remaining[:top_k])
            for c in selected:
                result.append({
                    "scene_id": c["scene_id"],
                    "event_id": c["event_id"],
                    "event_stage": c["event_stage"],
                    "offset": c["offset"],
                    "size": c["size"],
                    "character_titles": c.get("character_titles") or {},
                })
        return result
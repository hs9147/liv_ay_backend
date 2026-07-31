"""RAG 인덱싱 훅 (v3.0 §5-5) — 저장 시 임베딩 생성 (BackgroundTasks에서 실행).

- scene 노드: 본문 임베딩을 `studio_scene_nodes.embedding`(005)에 채움 — 텍스트 원천과 공존.
- world 노드: `glossary[].definition`(E8)·`lore_text`를 `studio_rag`(006)에 텍스트 사본+임베딩 upsert.
기존 embedding 파이프라인(`app.shared.embedding_service.generate_embedding`) 재사용.
실패는 로깅 후 무시 — 인덱싱은 저장의 부수 작업이라 요청을 실패시키지 않는다(기존 패턴).
"""
import logging
from datetime import datetime, timezone

from app.core.supabase_client import get_supabase

logger = logging.getLogger(__name__)


class StudioRagIndexService:
    def __init__(self, sb=None):
        self.sb = sb if sb is not None else get_supabase()

    async def index_scene_node(self, node_id: str) -> None:
        """scene 본문 → studio_scene_nodes.embedding."""
        if not self.sb:
            return
        try:
            from app.shared.embedding_service import generate_embedding
            rows = (self.sb.table("studio_scene_nodes").select("*")
                    .eq("node_id", node_id).execute().data) or []
            text = (rows[0].get("text") or "").strip() if rows else ""
            if not text:
                return
            embedding = await generate_embedding(text[:8000])
            if not embedding or not any(embedding):
                return
            (self.sb.table("studio_scene_nodes")
             .update({"embedding": embedding, "updated_at": datetime.now(timezone.utc).isoformat()})
             .eq("node_id", node_id).execute())
            logger.info(f"[rag] scene indexed: {node_id}")
        except Exception as e:
            logger.warning(
                f"[rag] scene index failed: {e}",
                extra={"op": "rag.index.scene", "node_id": node_id},
                exc_info=True,
            )

    async def index_world_node(self, uid: str, node: dict) -> None:
        """world의 glossary/lore → studio_rag upsert (삭제된 항목 정리 포함)."""
        if not self.sb:
            return
        try:
            from app.shared.embedding_service import generate_embeddings
            node_id = node.get("node_id") or ""
            units: list[tuple[str, str, str]] = []  # (unit_type, unit_id, text)
            lore = (node.get("lore_text") or "").strip()
            if lore:
                units.append(("lore", "lore", lore[:8000]))
            for term in node.get("glossary") or []:
                definition = (term.get("definition") or "").strip()
                tid = term.get("id") or term.get("term") or ""
                if definition and tid:
                    units.append(("glossary", str(tid),
                                  f"{term.get('term') or ''}: {definition}"[:2000]))

            # 현재 노드에 없는 기존 행 정리 후 upsert
            self.sb.table("studio_rag").delete().eq("node_id", node_id).execute()
            if not units:
                return
            embeddings = await generate_embeddings([t for _, _, t in units])
            now = datetime.now(timezone.utc).isoformat()
            for (unit_type, unit_id, text), emb in zip(units, embeddings):
                self.sb.table("studio_rag").insert({
                    "owner_uid": uid, "node_id": node_id, "unit_type": unit_type,
                    "unit_id": unit_id, "text": text,
                    "embedding": emb if emb and any(emb) else None,
                    "updated_at": now,
                }).execute()
            logger.info(f"[rag] world indexed: {node_id} ({len(units)} units)")
        except Exception as e:
            logger.warning(
                f"[rag] world index failed: {e}",
                extra={"op": "rag.index.world", "node_id": node.get("node_id")},
                exc_info=True,
            )

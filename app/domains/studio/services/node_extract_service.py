"""원문 → 노드 시드 생성 온램프 (스키마 명세 v3.0 §5).

원문(context) → 기존 구조 추출(`ContentStructureExtractService`, AI 소유) → 노드 그래프
시드(character/scene/event + 큐레이션 Work). 여기는 **매핑만** — AI 호출은 기존 서비스.
추출은 1회 시드이고 이후 노드가 정본(재추출 강제 아님).
단일 언어(K5): title/synopsis는 primary_locale 값만 사용, scene/event는 원문 그대로.
"""
import logging

from google.cloud.firestore import Client

from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeCreateRequest

logger = logging.getLogger(__name__)


class StudioNodeExtractService:
    def __init__(self, db: Client, sb=None):
        self.graph = StudioNodeGraphService(db, sb)

    async def extract_to_nodes(self, uid: str, *, context: str, source_language: str,
                               max_characters: int, max_events: int, work_kind: str = "vn") -> dict:
        # 무거운 AI 의존성은 지연 임포트 (기존 content 라우트와 동일 패턴)
        from app.shared.content_structure_extract_service import ContentStructureExtractService
        result = await ContentStructureExtractService().extract(
            context=context,
            source_language=source_language,
            max_characters=max_characters,
            max_events=max_events,
        )
        return self._materialize(uid, result, work_kind, source_language)

    def _materialize(self, uid: str, result: dict, work_kind: str, primary: str) -> dict:
        def _create(node_type: str, data: dict, order=None) -> str:
            node = self.graph.create_node(uid, StudioGraphNodeCreateRequest(
                type=node_type, order=order, data=data))
            return node["node_id"]

        char_ids = [
            _create("character", {
                "static": ch.get("static") or {},
                "behavioral": ch.get("behavioral") or {},
                "is_protagonist": bool(ch.get("is_protagonist")),
            })
            for ch in result.get("characters") or []
        ]

        # 추출 scene_id → 신규 노드 ID (event.scene_refs 재결선용)
        scene_map: dict[str, str] = {}
        scene_ids: list[str] = []
        for i, sc in enumerate(result.get("scenes") or []):
            nid = _create("scene", {
                "text": sc.get("text") or "",
                "summary": sc.get("summary") or "",
                "event_stage_labels": sc.get("event_stage_labels") or [],
            }, order=i)
            scene_ids.append(nid)
            if sc.get("scene_id"):
                scene_map[sc["scene_id"]] = nid

        event_ids = [
            _create("event", {
                "name": ev.get("name") or "",
                "description": ev.get("summary") or "",
                "priority": ev.get("priority", 1),
                "scene_refs": [scene_map[s] for s in (ev.get("scene_ids") or []) if s in scene_map],
                "stage_range": ev.get("stage_range") or [],
            })
            for ev in result.get("events") or []
        ]

        # 큐레이션 Work 노드 — 시드된 노드들을 참조 (v1.0 story 노드 역할)
        title = (result.get("title_i18n") or {}).get(primary, "")
        synopsis = (result.get("synopsis_i18n") or {}).get(primary, "")
        refs = [{"node_id": n} for n in scene_ids + event_ids + char_ids]
        work_id = _create("work", {
            "kind": work_kind, "title": title, "synopsis": synopsis, "refs": refs})

        warnings = list(result.get("warnings") or [])
        if result.get("initial_relations"):
            warnings.append("initial_relations는 시드에서 생략 — 에디터에서 관계 설정")

        logger.info(f"Studio extract→nodes: work={work_id} "
                    f"({len(char_ids)}c/{len(scene_ids)}s/{len(event_ids)}e) by {uid}")
        return {
            "work_node_id": work_id,
            "created": {"character": len(char_ids), "scene": len(scene_ids),
                        "event": len(event_ids), "work": 1},
            "warnings": warnings,
        }

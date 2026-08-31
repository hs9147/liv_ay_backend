"""원문 → 노드 시드 생성 온램프 (스키마 명세 v3.0 §5).

원문(context) → 기존 구조 추출(`ContentStructureExtractService`, AI 소유) → 노드 그래프
시드(character/scene/event + 큐레이션 Work). 여기는 **매핑만** — AI 호출은 기존 서비스.
추출은 1회 시드이고 이후 노드가 정본(재추출 강제 아님).
단일 언어(K5): title/synopsis는 primary_locale 값만 사용, scene/event는 원문 그대로.
"""
import logging

from google.cloud.firestore import Client

from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest

logger = logging.getLogger(__name__)


class StudioNodeExtractService:
    def __init__(self, db: Client, sb=None):
        self.graph = StudioNodeGraphService(db, sb)

    async def extract_to_nodes(self, uid: str, *, context: str, source_language: str,
                               max_characters: int, max_events: int, work_kind: str = "vn",
                               into_work_id: str | None = None) -> dict:
        # 무거운 AI 의존성은 지연 임포트 (기존 content 라우트와 동일 패턴)
        from app.shared.content_structure_extract_service import ContentStructureExtractService
        result = await ContentStructureExtractService().extract(
            context=context,
            source_language=source_language,
            max_characters=max_characters,
            max_events=max_events,
        )
        return self._materialize(uid, result, work_kind, source_language, into_work_id)

    def _materialize(self, uid: str, result: dict, work_kind: str, primary: str,
                     into_work_id: str | None = None) -> dict:
        # 생성형 AI 산출물 표시의 근거 — 이 노드들은 AI 추출을 거쳐 나왔다.
        #
        # **"AI가 썼다"는 뜻이 아니다.** 본문은 작가가 붙여넣은 원문이고(위 §6 "원문
        # 그대로"), AI가 한 일은 인물·씬·사건으로 나눈 것이다. 다만 나누는 과정에서
        # 모델이 원문을 그대로 옮겼는지는 **증명할 수 없으므로**, AI를 거쳤다는
        # 사실까지만 기록한다. 작가가 쓴 글을 "AI 생성"으로 표시하면 그것도 허위표시다.
        origin = {"kind": "ai_extract"}

        def _create(node_type: str, data: dict, order=None) -> dict:
            return self.graph.create_node(uid, StudioGraphNodeCreateRequest(
                type=node_type, order=order, data=data), origin=origin)

        char_nodes = [
            _create("character", {
                "static": ch.get("static") or {},
                "behavioral": ch.get("behavioral") or {},
                "is_protagonist": bool(ch.get("is_protagonist")),
            })
            for ch in result.get("characters") or []
        ]
        char_ids = [n["node_id"] for n in char_nodes]
        name_to_id = {(n.get("static") or {}).get("name"): n["node_id"]
                      for n in char_nodes if (n.get("static") or {}).get("name")}

        # 추출 scene_id → 신규 노드 ID (event.scene_refs 재결선용)
        scene_map: dict[str, str] = {}
        scene_ids: list[str] = []
        for i, sc in enumerate(result.get("scenes") or []):
            node = _create("scene", {
                "text": sc.get("text") or "",
                "summary": sc.get("summary") or "",
                "event_stage_labels": sc.get("event_stage_labels") or [],
            }, order=i)
            scene_ids.append(node["node_id"])
            if sc.get("scene_id"):
                scene_map[sc["scene_id"]] = node["node_id"]

        event_ids = [
            _create("event", {
                "name": ev.get("name") or "",
                "description": ev.get("summary") or "",
                "priority": ev.get("priority", 1),
                "scene_refs": [scene_map[s] for s in (ev.get("scene_ids") or []) if s in scene_map],
                "stage_range": ev.get("stage_range") or [],
            })["node_id"]
            for ev in result.get("events") or []
        ]

        # initial_relations → 캐릭터 변수 시드: 최초(order 0) 관계 델타 (E9와 동형).
        # 최초(min)=initial_relations, 최종(max)=속편 (v3.0 §2.2). 방향성 a→b.
        self._seed_relations(uid, result.get("initial_relations") or [], name_to_id, char_nodes)

        # 큐레이션 Work 노드 — 시드된 노드들을 참조 (v1.0 story 노드 역할)
        title = (result.get("title_i18n") or {}).get(primary, "")
        synopsis = (result.get("synopsis_i18n") or {}).get(primary, "")
        refs = [{"node_id": n} for n in scene_ids + event_ids + char_ids]

        if into_work_id:
            # **회차를 채운다.** 있던 참조를 지우지 않고 뒤에 잇는다 — 두 번 추출하면
            # 두 벌이 쌓이는 것이 맞다(작가가 빼는 것은 언제나 할 수 있지만, 없어진
            # 것을 되살리지는 못한다). 제목·시놉시스는 건드리지 않는다: 회차 이름은
            # 작가가 지은 것이고 원문이 그것을 덮으면 안 된다.
            target = self.graph.get_node(uid, into_work_id)
            if target.get("type") != "work":
                raise AppError("STUDIO_NODE_NOT_FOUND")
            merged = (target.get("refs") or []) + refs
            self.graph.update_node(uid, into_work_id, StudioGraphNodeUpdateRequest(
                base_updated_at=target["updated_at"], data={"refs": merged}))
            work_id = into_work_id
        else:
            work_id = _create("work", {
                "kind": work_kind, "title": title, "synopsis": synopsis, "refs": refs})["node_id"]

        logger.info(f"Studio extract→nodes: work={work_id} "
                    f"({len(char_ids)}c/{len(scene_ids)}s/{len(event_ids)}e) by {uid}")
        return {
            "work_node_id": work_id,
            "created": {"character": len(char_ids), "scene": len(scene_ids),
                        "event": len(event_ids), "work": 1},
            "scene_node_ids": scene_ids,  # 호출측(라우트)의 RAG 인덱싱 스케줄용
            "warnings": list(result.get("warnings") or []),
        }

    def _seed_relations(self, uid, relations, name_to_id, char_nodes) -> None:
        node_by_id = {n["node_id"]: n for n in char_nodes}
        rels_by_a: dict[str, dict] = {}
        for rel in relations:
            a, b = name_to_id.get(rel.get("char_a")), name_to_id.get(rel.get("char_b"))
            if not a or not b:
                continue
            rels_by_a.setdefault(a, {})[b] = {
                "affection": rel.get("affection", 0), "hostility": rel.get("hostility", 0),
                "trust": rel.get("trust", 0), "fear": rel.get("fear", 0)}
        for a_id, rels in rels_by_a.items():
            self.graph.update_node(uid, a_id, StudioGraphNodeUpdateRequest(
                base_updated_at=node_by_id[a_id]["updated_at"],
                data={"variables": [{"order": 0, "delta": {"relationships": rels}}]}))

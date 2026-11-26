"""원문 → 노드 시드 생성 온램프.

원문(context) → 원작 도서관 짓기(메모리, `CanonBuilder`) → 노드 그래프 시드
(회=scene, 인물 카드=character, 사건=event + 큐레이션 Work). 여기는 **매핑만**이다.
추출은 1회 시드이고 이후 노드가 정본이다(재추출 강제 아님).
"""
import logging

from google.cloud.firestore import Client

from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest

logger = logging.getLogger(__name__)


class StudioNodeExtractService:
    def __init__(self, db: Client, sb=None, llm=None):
        """llm: 도서관 짓기에 쓸 LLM(테스트 주입용, 비우면 기본 Vertex)."""
        self.graph = StudioNodeGraphService(db, sb)
        self.llm = llm

    async def extract_to_nodes(self, uid: str, *, context: str, source_language: str,
                               max_characters: int, max_events: int, work_kind: str = "vn",
                               into_work_id: str | None = None) -> dict:
        # 무거운 AI 의존성은 지연 임포트. 임베딩은 노드 시드에 쓰지 않으므로 만들지 않는다.
        from app.domains.canon.build import CanonBuilder
        from app.domains.canon.store import MemoryCanonStore

        async def no_embed(texts):
            return [None] * len(texts)
        store = MemoryCanonStore()
        builder = CanonBuilder(store, llm=self.llm, embed=no_embed) if self.llm else CanonBuilder(store, embed=no_embed)
        result = await builder.build("extract", context)
        library = {t: await store.get(t, "extract") for t in ("canon_chapters", "canon_characters", "canon_events")}
        return self._materialize(uid, context, library, result, work_kind, max_characters, max_events,
                                 into_work_id)

    def _materialize(self, uid: str, context: str, library: dict, result: dict, work_kind: str,
                     max_characters: int, max_events: int, into_work_id: str | None = None) -> dict:
        # 생성형 AI 산출물 표시의 근거 — 이 노드들은 AI 추출을 거쳐 나왔다.
        # **"AI가 썼다"는 뜻이 아니다.** 본문은 작가가 붙여넣은 원문이고 AI는 나누기만 했다.
        origin = {"kind": "ai_extract"}

        def _create(node_type: str, data: dict, order=None) -> dict:
            return self.graph.create_node(uid, StudioGraphNodeCreateRequest(
                type=node_type, order=order, data=data), origin=origin)

        cards = sorted(library["canon_characters"], key=lambda c: (-c["appearances"], c["first_chapter"]))
        char_ids = [_create("character", {
            "static": {"name": c["name"], "intro": c["description"], "titles": c["aliases"], "job": c["faction"]},
            "behavioral": {}, "is_protagonist": False,
        })["node_id"] for c in cards[:max_characters]]

        chapter_scene: dict[int, str] = {}
        scene_ids: list[str] = []
        for i, ch in enumerate(sorted(library["canon_chapters"], key=lambda c: c["chapter_no"])):
            node = _create("scene", {"text": context[ch["start_pos"]:ch["end_pos"]].strip(),
                                     "summary": ch["summary"]}, order=i)
            scene_ids.append(node["node_id"])
            chapter_scene[ch["chapter_no"]] = node["node_id"]

        events = sorted(library["canon_events"], key=lambda e: (e["chapter_no"], e["event_no"]))[:max_events]
        event_ids = [_create("event", {
            "name": e["summary"][:40], "description": e["summary"], "priority": 1,
            "scene_refs": [chapter_scene[e["chapter_no"]]] if e["chapter_no"] in chapter_scene else [],
        })["node_id"] for e in events]

        title, synopsis = "", result.get("overview", "")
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
            "warnings": [f"chapter {n}: extraction failed" for n in result.get("failed_chapters") or []],
        }

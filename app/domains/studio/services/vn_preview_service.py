"""초안 노드 → 원문(발행과 같은 규칙) → 미리보기 엔진. 발행 부수 효과는 호출하지 않는다."""
from copy import deepcopy

from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.domains.studio.services.node_publish_service import StudioNodePublishService, publish_meta, studio_source_text


def _ids(refs):
    return [r if isinstance(r, str) else r["node_id"] for r in refs or []]


class StudioVnPreviewService:
    def __init__(self, db, sb=None):
        self.graph = StudioNodeGraphService(db, sb)

    def payload(self, uid, work_id):
        work = self.graph.get_node(uid, work_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        selected = set(_ids(work.get("refs")))
        all_nodes = {n["node_id"]: n for n in self.graph.list_nodes(uid)}
        # 사건의 씬 목록, 씬의 인물 참조도 발행 입력에 포함한다.
        for nid in list(selected):
            node = all_nodes.get(nid) or {}
            if node.get("type") == "event":
                selected.update(_ids(node.get("scene_refs")))
                selected.update(n["node_id"] for n in all_nodes.values()
                                if n.get("type") == "scene" and n.get("event_ref") == nid)
        for nid in list(selected):
            node = all_nodes.get(nid) or {}
            if node.get("type") == "scene":
                selected.update(_ids(node.get("character_refs")))
        expanded = deepcopy(work)
        expanded["refs"] = [{"node_id": nid} for nid in sorted(selected)]
        publisher = StudioNodePublishService(self.graph.db, self.graph.sb)
        nodes, bodies = publisher._gather(uid, expanded)
        meta = publish_meta(expanded)
        return {"title": meta["title"], "is_adult": meta["is_adult"],
                "text": studio_source_text(expanded, nodes, bodies)}

"""원본 소스 반영 — 노드 버전 diff + 참조 pin apply (스키마 명세 v3.0 §3.3).

Work의 참조(`refs[].pinned_version`)가 소스 노드의 최신 버전보다 뒤처지면 "업데이트 가능"으로
보고하고, 원작자가 **opt-in apply**로 pin을 최신으로 갱신한다(부분 병합 없음, K2/K4 노드 입도).
기본 원작자 단독 사용(결정 15-6)이라 참조자 = 본인 다른 Work.
"""
import logging

from google.cloud.firestore import Client

from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeUpdateRequest

logger = logging.getLogger(__name__)

# 버전 diff에서 제외할 봉투(envelope) 필드 — 내용 변경만 본다
_ENVELOPE = {"node_id", "type", "owner_uid", "version", "order",
             "created_at", "updated_at", "license", "origin", "primary_locale"}


def diff_snapshots(old: dict, new: dict) -> dict:
    """두 노드 스냅샷의 구조 diff (필드 단위 add/remove/change). 봉투 필드 제외."""
    old = {k: v for k, v in (old or {}).items() if k not in _ENVELOPE}
    new = {k: v for k, v in (new or {}).items() if k not in _ENVELOPE}
    result = {"added": {}, "removed": {}, "changed": {}}
    for k in set(old) | set(new):
        if k not in old:
            result["added"][k] = new[k]
        elif k not in new:
            result["removed"][k] = old[k]
        elif old[k] != new[k]:
            result["changed"][k] = {"from": old[k], "to": new[k]}
    return result


class StudioNodeApplyService:
    def __init__(self, db: Client, sb=None):
        self.graph = StudioNodeGraphService(db, sb)

    def _owned_work(self, uid: str, work_id: str) -> dict:
        work = self.graph.get_node(uid, work_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        return work

    def available_updates(self, uid: str, work_id: str) -> list[dict]:
        """pin이 소스 최신 버전보다 뒤처진 참조 목록."""
        work = self._owned_work(uid, work_id)
        out = []
        for r in work.get("refs") or []:
            nid = r.get("node_id")
            latest = self.graph.latest_version(nid)
            pinned = r.get("pinned_version")
            if latest is not None and pinned != latest:
                out.append({"node_id": nid, "pinned_version": pinned, "latest_version": latest})
        return out

    def preview_update(self, uid: str, work_id: str, ref_node_id: str) -> dict:
        """apply 전 diff (pin된 버전 ↔ 최신). pin 없으면 최신 전체가 added."""
        work = self._owned_work(uid, work_id)
        ref = next((r for r in work.get("refs") or [] if r.get("node_id") == ref_node_id), None)
        if ref is None:
            raise AppError("STUDIO_REF_NOT_FOUND", node_id=ref_node_id)
        latest = self.graph.latest_version(ref_node_id)
        if latest is None:
            raise AppError("STUDIO_NO_VERSION", node_id=ref_node_id)
        pinned = ref.get("pinned_version")
        old = self.graph.version_snapshot(ref_node_id, pinned) if pinned else {}
        new = self.graph.version_snapshot(ref_node_id, latest)
        return {"node_id": ref_node_id, "from": pinned, "to": latest,
                "diff": diff_snapshots(old, new)}

    def apply_update(self, uid: str, work_id: str, ref_node_id: str) -> dict:
        """opt-in: 참조 pin을 소스 최신 버전으로 갱신 (diff 반환). 부분 병합 없음."""
        preview = self.preview_update(uid, work_id, ref_node_id)
        work = self.graph.get_node(uid, work_id)
        refs = [dict(r) for r in work.get("refs") or []]
        for r in refs:
            if r.get("node_id") == ref_node_id:
                r["pinned_version"] = preview["to"]
        self.graph.update_node(uid, work_id, StudioGraphNodeUpdateRequest(
            base_updated_at=work.get("updated_at"), data={"refs": refs}))
        logger.info(f"Ref apply: work {work_id} ← {ref_node_id}@v{preview['to']} by {uid}")
        return preview

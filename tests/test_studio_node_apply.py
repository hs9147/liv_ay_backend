"""StudioNodeApply — 원본 소스 반영: 버전 diff + 참조 pin apply (opt-in)."""
import pytest

from app.core.errors import AppError
from app.domains.studio.services.node_apply_service import (
    StudioNodeApplyService,
    diff_snapshots,
)
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"


# ── diff_snapshots (순수) ────────────────────────────────────

def test_diff_ignores_envelope_reports_content():
    old = {"node_id": "n", "version": 1, "static": {"name": "리나"}, "is_protagonist": False}
    new = {"node_id": "n", "version": 2, "static": {"name": "세라"}, "is_protagonist": True}
    d = diff_snapshots(old, new)
    assert d["changed"]["static"] == {"from": {"name": "리나"}, "to": {"name": "세라"}}
    assert d["changed"]["is_protagonist"] == {"from": False, "to": True}
    assert "version" not in d["changed"]  # 봉투 필드 제외


# ── apply 흐름 ───────────────────────────────────────────────

@pytest.fixture
def env():
    db, sb = FakeDB(), FakeSupabase()
    return StudioNodeGraphService(db, sb), StudioNodeApplyService(db, sb)


def _versioned_char_and_work(g):
    ch = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "리나"}}))
    g.create_version(UID, ch["node_id"])  # v1 스냅샷 (name 리나)
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛",
        "refs": [{"node_id": ch["node_id"], "pinned_version": 1}]}))
    return ch["node_id"], work["node_id"]


def _bump_char(g, ch_id, name):
    cur = g.get_node(UID, ch_id)
    g.update_node(UID, ch_id, StudioGraphNodeUpdateRequest(
        base_updated_at=cur["updated_at"], data={"static": {"name": name}}))
    g.create_version(UID, ch_id)  # 새 버전 스냅샷


def test_no_update_when_pin_is_latest(env):
    g, apply = env
    _, work_id = _versioned_char_and_work(g)
    assert apply.available_updates(UID, work_id) == []


def test_update_available_then_preview_then_apply(env):
    g, apply = env
    ch_id, work_id = _versioned_char_and_work(g)
    _bump_char(g, ch_id, "세라")  # v2 스냅샷 (name 세라)

    avail = apply.available_updates(UID, work_id)
    assert avail == [{"node_id": ch_id, "pinned_version": 1, "latest_version": 2}]

    preview = apply.preview_update(UID, work_id, ch_id)
    assert preview["from"] == 1 and preview["to"] == 2
    assert preview["diff"]["changed"]["static"] == {"from": {"name": "리나"}, "to": {"name": "세라"}}

    result = apply.apply_update(UID, work_id, ch_id)
    assert result["to"] == 2
    # pin이 최신으로 갱신 → 더 이상 업데이트 없음
    assert apply.available_updates(UID, work_id) == []
    work = g.get_node(UID, work_id)
    assert work["refs"][0]["pinned_version"] == 2


def test_apply_rejects_non_work(env):
    g, apply = env
    ch = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "x"}}))
    with pytest.raises(AppError) as e:
        apply.available_updates(UID, ch["node_id"])
    assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"

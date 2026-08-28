"""StudioPurgeService — 탈퇴자 Studio 데이터 삭제 (A-2 즉시 삭제).

경계가 셋이라 그 셋을 다 본다: Firestore 노드+버전, Supabase 세 테이블, GCS 접두사.
"""
from unittest.mock import patch

import pytest

from app.domains.studio.services.purge_service import PURGE_FLAG, StudioPurgeService
from app.models.studio import StudioGraphNodeCreateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"
OTHER = "uid2"


@pytest.fixture
def svc():
    return StudioPurgeService(FakeDB(), FakeSupabase())


def _seed(svc, uid):
    """서로 참조하는 노드 한 벌 — 노드 단위 삭제가 막히는 바로 그 모양."""
    g = svc.graph
    scene = g.create_node(uid, StudioGraphNodeCreateRequest(
        type="scene", data={"title": "1막", "text": "긴 본문"}))
    ch = g.create_node(uid, StudioGraphNodeCreateRequest(
        type="character", data={"static": {"name": "리나"}}))
    work = g.create_node(uid, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛",
        "refs": [{"node_id": scene["node_id"]}, {"node_id": ch["node_id"]}]}))
    g.create_version(uid, work["node_id"], event="publish")
    g.write_work_translation(uid, work["node_id"], "en", {ch["node_id"]: {"name": "Rina"}})
    svc.sb.table("studio_rag").insert(
        {"node_id": "nd_w", "owner_uid": uid, "unit_type": "lore", "unit_id": "lore"}).execute()
    return work, scene, ch


def _rows(svc, table):
    return svc.sb.table(table).select("*").execute().data


def test_purges_every_store_for_that_owner(svc):
    work, scene, ch = _seed(svc, UID)

    with patch("app.shared.media_storage.delete_prefix", return_value=3) as prefix:
        out = svc.purge_owner(UID)

    assert out == {"nodes": 3, "assets": 3}
    # 그림과 이관본 둘 다. 이관본을 남기면 지운 산문이 그 JSON 안에 그대로 남는다.
    assert [c.args[0] for c in prefix.call_args_list] == [
        f"studio_assets/{UID}/", f"studio_archive/{UID}/"]
    assert svc.db.collection("studio_nodes").docs == {}
    for table in ("studio_scene_nodes", "studio_work_translations", "studio_rag"):
        assert _rows(svc, table) == []
    # 버전 서브컬렉션도 남지 않는다
    versions = svc.db.collection("studio_nodes").subs.get((work["node_id"], "versions"))
    assert versions is None or versions.docs == {}


def test_referenced_nodes_do_not_block_the_purge(svc):
    """delete_node는 참조 중인 노드를 거절한다 — 계정 삭제에서는 그러면 아무것도 안 지워진다."""
    _seed(svc, UID)
    with patch("app.shared.media_storage.delete_prefix", return_value=0):
        assert svc.purge_owner(UID)["nodes"] == 3
    assert svc.db.collection("studio_nodes").docs == {}


def test_leaves_other_owners_alone(svc):
    _seed(svc, UID)
    _seed(svc, OTHER)

    with patch("app.shared.media_storage.delete_prefix", return_value=0):
        svc.purge_owner(UID)

    left = [n["owner_uid"] for n in svc.db.collection("studio_nodes").docs.values()]
    assert left == [OTHER, OTHER, OTHER]
    assert all(r["owner_uid"] == OTHER for r in _rows(svc, "studio_scene_nodes"))
    assert all(r["owner_uid"] == OTHER for r in _rows(svc, "studio_work_translations"))


def test_a_failed_asset_delete_does_not_stop_the_purge(svc):
    """에셋을 못 지웠다고 멈추면 산문이 계속 남는다."""
    _seed(svc, UID)
    with patch("app.shared.media_storage.delete_prefix", side_effect=RuntimeError("gcs down")):
        out = svc.purge_owner(UID)
    assert out["nodes"] == 3 and out["assets"] == 0
    assert svc.db.collection("studio_nodes").docs == {}


def test_cohort_clears_the_flag_last(svc):
    users = svc.db.collection("users")
    users.document(UID).set({"uid": UID, PURGE_FLAG: "2026-08-28T00:00:00Z"})
    users.document(OTHER).set({"uid": OTHER})   # 표식이 붙은 적 없는 사람
    _seed(svc, UID)
    _seed(svc, OTHER)

    with patch("app.shared.media_storage.delete_prefix", return_value=0):
        out = svc.run_withdrawn_cohort()

    assert out == {"purged_users": 1, "purged_nodes": 3, "remaining": 0}
    assert PURGE_FLAG not in users.document(UID).get().to_dict()
    # 표식 없는 사람은 건드리지 않는다
    assert [n["owner_uid"] for n in svc.db.collection("studio_nodes").docs.values()] == [
        OTHER, OTHER, OTHER]

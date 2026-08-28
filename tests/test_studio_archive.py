"""StudioArchiveService — 만료 이관과 재구독 복원 (A-2 ②).

되살린 뒤가 이관 전과 같은가를 본다 — 씬 본문과 번역까지. 그 둘은 Firestore 문서에
없어서(005·007) 이관본이 따로 챙기지 않으면 소리 없이 사라진다.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.archive_service import (
    ARCHIVED_FLAG,
    StudioArchiveService,
    archive_path,
)
from app.models.studio import StudioGraphNodeCreateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"


@pytest.fixture
def svc():
    return StudioArchiveService(FakeDB(), FakeSupabase())


@pytest.fixture
def gcs():
    """이관본 한 자리 — 경로 → payload."""
    store: dict[str, dict] = {}
    with patch("app.shared.media_storage.upload_json",
               side_effect=lambda payload, path: store.__setitem__(path, payload)), \
         patch("app.shared.media_storage.download_json",
               side_effect=lambda path: store.get(path)), \
         patch("app.shared.media_storage.set_prefix_storage_class", return_value=2):
        yield store


def _seed(svc, uid=UID):
    g = svc.graph
    scene = g.create_node(uid, StudioGraphNodeCreateRequest(
        type="scene", data={"title": "1막", "text": "긴 본문", "summary": "요약"}))
    ch = g.create_node(uid, StudioGraphNodeCreateRequest(
        type="character", data={"static": {"name": "리나"}}))
    work = g.create_node(uid, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛",
        "refs": [{"node_id": scene["node_id"]}, {"node_id": ch["node_id"]}]}))
    g.write_work_translation(uid, work["node_id"], "en", {ch["node_id"]: {"name": "Rina"}})
    g._ref(work["node_id"]).update({"translations_locales": ["en"]})
    return work, scene, ch


def test_archive_moves_the_tree_out_and_leaves_the_pictures(svc, gcs):
    _seed(svc)
    out = svc.archive_owner(UID)

    assert out["nodes"] == 3
    assert svc.db.collection("studio_nodes").docs == {}
    assert svc.sb.table("studio_scene_nodes").select("*").execute().data == []
    assert svc.sb.table("studio_work_translations").select("*").execute().data == []
    # 그림은 지우지 않는다 — 되살릴 때 돌려줘야 한다. 클래스만 내린다.
    assert out["assets"] == 2
    assert archive_path(UID) in gcs


def test_restore_brings_back_scene_text_and_translations(svc, gcs):
    """씬 본문과 번역은 노드 문서에 없다 — 이관본이 따로 챙기지 않으면 사라진다."""
    work, scene, ch = _seed(svc)
    svc.archive_owner(UID)

    out = svc.restore_owner(UID)

    assert out["nodes"] == 3
    got = svc.graph.get_node(UID, scene["node_id"])
    assert got["text"] == "긴 본문" and got["summary"] == "요약"
    assert svc.graph.work_translation(UID, work["node_id"], "en") == {
        ch["node_id"]: {"name": "Rina"}}
    # 씬 본문이 Firestore로 새어 들어가지 않았다
    assert "text" not in svc.graph._ref(scene["node_id"]).get().to_dict()


def test_restore_refuses_to_overwrite_current_work(svc, gcs):
    """되살리기는 통째로 덮어쓴다 — 이관 뒤에 만든 것이 있으면 소리 없이 사라진다."""
    _seed(svc)
    svc.archive_owner(UID)
    svc.graph.create_node(UID, StudioGraphNodeCreateRequest(
        type="world", data={"name": "새 세계"}))

    with pytest.raises(AppError) as e:
        svc.restore_owner(UID)
    assert e.value.code == "STUDIO_ARCHIVE_RESTORE_NOT_EMPTY"


def test_restore_without_an_archive_says_so(svc, gcs):
    with pytest.raises(AppError) as e:
        svc.restore_owner(UID)
    assert e.value.code == "STUDIO_ARCHIVE_NOT_FOUND"


def test_has_archive_reports_what_the_screen_needs(svc, gcs):
    assert svc.has_archive(UID) == {"exists": False}
    _seed(svc)
    svc.archive_owner(UID)
    got = svc.has_archive(UID)
    assert got["exists"] is True and got["nodes"] == 3


# ── 코호트 ───────────────────────────────────────────────────

def _expired(days_ago):
    return datetime.now(timezone.utc) - timedelta(days=days_ago)


def test_cohort_takes_expired_but_not_still_inside_the_month(svc, gcs):
    users = svc.db.collection("users")
    users.document(UID).set({"subscription": {"expires_at": _expired(40)}})
    _seed(svc)

    out = svc.run_expired_cohort()

    assert out == {"archived_users": 1, "archived_nodes": 3}
    assert ARCHIVED_FLAG in users.document(UID).get().to_dict()


def test_cohort_skips_pro_creator_and_the_already_archived(svc, gcs):
    """등급은 만료가 없는 다른 축이다 — 그 사람의 작업물은 만료 사용자의 것이 아니다."""
    users = svc.db.collection("users")
    users.document(UID).set({
        "subscription": {"expires_at": _expired(40)},
        "creator_grade": {"grade": "pro_creator"},
    })
    _seed(svc)

    assert svc.run_expired_cohort() == {"archived_users": 0, "archived_nodes": 0}
    assert len(svc.db.collection("studio_nodes").docs) == 3

    users.document(UID).set({"subscription": {"expires_at": _expired(40)},
                             ARCHIVED_FLAG: _expired(1)})
    assert svc.run_expired_cohort() == {"archived_users": 0, "archived_nodes": 0}

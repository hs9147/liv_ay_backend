from copy import deepcopy
from datetime import timedelta

import pytest

from app.core.errors import AppError, AppPermissionError
from app.models.studio import StudioGraphNodeCreateRequest, StudioNodeForkRequest
from tests.test_studio_node_graph_service import svc, UID  # noqa: F401


def create(svc, kind="character", data=None):
    return svc.create_node(UID, StudioGraphNodeCreateRequest(type=kind, data=data or {}),
                           origin={"kind": "ai_extract"}, primary_locale="en")


def test_fork_is_independent_private_and_preserves_ai_provenance(svc):
    original = create(svc, data={"static": {"name": "Hero"}, "variables": [{"delta": {"energy": 10}}]})
    fork = svc.fork_node(UID, original["node_id"], StudioNodeForkRequest(base_updated_at=original["updated_at"]))
    assert fork["node_id"] != original["node_id"]
    assert fork["primary_locale"] == "en"
    assert fork["license"] == {"mode": "private"}
    assert fork["version"] == 1
    assert fork["origin"]["forked_from"] == original["node_id"]
    assert fork["origin"]["kind"] == "ai_extract"
    fork["variables"][0]["delta"]["energy"] = 20
    assert svc.get_node(UID, original["node_id"])["variables"][0]["delta"]["energy"] == 10


def test_scene_fork_copies_body_into_new_row(svc):
    original = create(svc, "scene", {"text": "Original body", "summary": "Summary", "title": "S"})
    fork = svc.fork_node(UID, original["node_id"], StudioNodeForkRequest(base_updated_at=original["updated_at"]))
    assert svc.get_node(UID, fork["node_id"])["text"] == "Original body"
    svc._write_scene_body(UID, fork["node_id"], {"text": "Changed"})
    assert svc.get_node(UID, original["node_id"])["text"] == "Original body"


def test_work_fork_does_not_copy_publication_or_translations(svc):
    original = create(svc, "work", {"kind": "vn", "title": "W"})
    svc._ref(original["node_id"]).update({"studio": {"published": [{"content_id": "cnt"}]},
                                            "translations_locales": ["en"]})
    fork = svc.fork_node(UID, original["node_id"], StudioNodeForkRequest(base_updated_at=original["updated_at"]))
    assert "studio" not in fork and "translations_locales" not in fork


def test_fork_from_owned_version(svc):
    original = create(svc, data={"static": {"name": "Current"}})
    old = deepcopy(original); old["static"]["name"] = "Previous"
    svc._ref(original["node_id"]).collection("versions").document("2").set({"snapshot": old})
    fork = svc.fork_node(UID, original["node_id"], StudioNodeForkRequest(
        base_updated_at=original["updated_at"], version_no=2))
    assert fork["static"]["name"] == "Previous"
    assert fork["origin"]["at_version"] == 2


def test_fork_rejects_other_owner(svc):
    original = create(svc)
    with pytest.raises(AppPermissionError):
        svc.fork_node("other", original["node_id"], StudioNodeForkRequest(base_updated_at=original["updated_at"]))


def test_fork_rejects_stale_editor_without_creating_node(svc):
    original = create(svc)
    with pytest.raises(AppError, match="STUDIO_NODE_CONFLICT"):
        svc.fork_node(UID, original["node_id"], StudioNodeForkRequest(
            base_updated_at=original["updated_at"] - timedelta(microseconds=1)))
    assert len(svc.list_nodes(UID)) == 1

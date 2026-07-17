"""수명주기·버전 복원 — 복원 전 자동 백업(restore-backup)과 노드 덮어쓰기."""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.domains.studio.services.lifecycle_service import StudioLifecycleService
from tests.test_studio_node_service import PID, UID, FakeDB

NOW = datetime.now(timezone.utc)


def _make_db():
    db = FakeDB()
    db.collection("studio_projects").document(PID).set({
        "project_id": PID, "owner_uid": UID, "primary_locale": "ko",
        "node_count": {"world": 1}, "status": "active", "updated_at": NOW})
    db.collection("studio_projects").document(PID).collection("nodes").document("nd_w").set({
        "node_id": "nd_w", "type": "world", "parent_id": None, "order": 1,
        "name_i18n": {"ko": "현재 세계"}, "updated_at": NOW})
    db.collection("studio_projects").document(PID).collection("versions").document("v1").set({
        "version_no": 1, "kind": "publish", "created_at": NOW, "source_updated_at": NOW})
    return db


def _gcs_with_snapshot(snapshot: dict):
    blob = MagicMock()
    blob.download_as_bytes.return_value = json.dumps(snapshot, default=str).encode()
    bucket = MagicMock()
    bucket.blob.return_value = blob
    return bucket


def test_restore_version_backs_up_then_overwrites():
    db = _make_db()
    svc = StudioLifecycleService(db)
    old_snapshot = {"schema": "studio-snapshot/v1", "nodes": [
        {"node_id": "nd_old", "type": "world", "parent_id": None, "order": 1,
         "name_i18n": {"ko": "복원된 세계"}}]}
    with patch.object(svc, "_gcs", return_value=("bkt", _gcs_with_snapshot(old_snapshot))), \
         patch.object(svc.versions, "_upload", return_value="https://gcs/backup.json"):
        result = svc.restore_version(UID, PID, 1)

    assert result["restored_version_no"] == 1
    nodes = db.collection("studio_projects").document(PID).collection("nodes").docs
    assert list(nodes.keys()) == ["nd_old"]  # 덮어쓰기 완료
    versions = db.collection("studio_projects").document(PID).collection("versions").docs
    backups = [v for v in versions.values() if v["kind"] == "restore-backup"]
    assert len(backups) == 1 and backups[0]["version_no"] == 2  # 복원 전 자동 백업


def test_archive_moves_nodes_to_gcs_and_marks_project():
    db = _make_db()
    svc = StudioLifecycleService(db)
    bucket = MagicMock()
    with patch.object(svc, "_gcs", return_value=("bkt", bucket)):
        result = svc.archive_project(UID, PID)

    assert result["status"] == "archived"
    bucket.blob.assert_called_with(f"studio_archive/{UID}/{PID}.json")
    assert db.collection("studio_projects").document(PID).collection("nodes").docs == {}
    project = db.collection("studio_projects").document(PID).get().to_dict()
    assert project["status"] == "archived" and project["archive_url"].endswith(f"{PID}.json")

"""StudioProjectService 단위 테스트 (Firestore mock)."""
from unittest.mock import MagicMock

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.project_service import (
    MAX_PROJECTS_PER_USER,
    StudioProjectService,
)
from app.models.studio import StudioProjectCreateRequest, StudioProjectUpdateRequest


def _make_db(existing_count=0, project_doc=None):
    db = MagicMock()
    docs = [MagicMock() for _ in range(existing_count)]
    db.collection.return_value.where.return_value.stream.return_value = iter(docs)

    doc_snapshot = MagicMock()
    if project_doc is None:
        doc_snapshot.exists = False
    else:
        doc_snapshot.exists = True
        doc_snapshot.to_dict.return_value = project_doc
    db.collection.return_value.document.return_value.get.return_value = doc_snapshot
    return db


def test_create_project_writes_schema_fields():
    db = _make_db(existing_count=0)
    svc = StudioProjectService(db)
    req = StudioProjectCreateRequest(title_i18n={"ko": "세계관"}, primary_locale="ko")

    data = svc.create_project("uid1", req)

    assert data["project_id"].startswith("prj_")
    assert data["owner_uid"] == "uid1"
    assert data["status"] == "active"
    assert data["node_count"] == {} and data["published_contents"] == []
    db.collection.return_value.document.return_value.set.assert_called_once()


def test_create_project_requires_primary_locale_title():
    svc = StudioProjectService(_make_db())
    req = StudioProjectCreateRequest(title_i18n={"en": "World"}, primary_locale="ko")
    with pytest.raises(AppError) as e:
        svc.create_project("uid1", req)
    assert e.value.code == "STUDIO_TITLE_REQUIRED"


def test_create_project_enforces_limit():
    db = _make_db(existing_count=MAX_PROJECTS_PER_USER)
    svc = StudioProjectService(db)
    req = StudioProjectCreateRequest(title_i18n={"ko": "초과"})
    with pytest.raises(AppError) as e:
        svc.create_project("uid1", req)
    assert e.value.code == "STUDIO_PROJECT_LIMIT"


def test_get_project_not_found():
    svc = StudioProjectService(_make_db(project_doc=None))
    with pytest.raises(AppError) as e:
        svc.get_project("uid1", "prj_x")
    assert e.value.code == "STUDIO_PROJECT_NOT_FOUND"


def test_get_project_denies_other_owner():
    svc = StudioProjectService(_make_db(project_doc={"owner_uid": "other"}))
    with pytest.raises(AppPermissionError):
        svc.get_project("uid1", "prj_x")


def test_update_project_noop_returns_data_without_write():
    doc = {"owner_uid": "uid1", "title_i18n": {"ko": "제목"}, "primary_locale": "ko"}
    db = _make_db(project_doc=doc)
    svc = StudioProjectService(db)

    result = svc.update_project("uid1", "prj_x", StudioProjectUpdateRequest())

    assert result == doc
    db.collection.return_value.document.return_value.update.assert_not_called()


def test_update_project_rejects_title_missing_for_new_primary_locale():
    doc = {"owner_uid": "uid1", "title_i18n": {"ko": "제목"}, "primary_locale": "ko"}
    svc = StudioProjectService(_make_db(project_doc=doc))
    with pytest.raises(AppError) as e:
        svc.update_project("uid1", "prj_x", StudioProjectUpdateRequest(primary_locale="ja"))
    assert e.value.code == "STUDIO_TITLE_REQUIRED"

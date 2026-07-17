"""A-4 단일 원본 — managed_by_studio 콘텐츠의 앱 편집 경로 서버 차단."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.entrypoints.app_api import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def auth():
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        uid="test_user", email="t@t.co")
    yield
    app.dependency_overrides.clear()


def _db_with_managed(managed: bool):
    db = MagicMock()
    doc = MagicMock()
    doc.exists = True
    doc.to_dict.return_value = {"managed_by_studio": managed}
    db.collection.return_value.document.return_value.get.return_value = doc
    return db


def test_update_blocked_for_studio_managed_content():
    with patch("app.domains.content.routes.content.get_db",
               return_value=_db_with_managed(True)):
        res = client.patch("/api/v1/content/cnt_x", json={"title": "변경 시도"})
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "STUDIO_MANAGED_CONTENT"


def test_draft_blocked_for_studio_managed_content():
    with patch("app.domains.content.routes.content.get_db",
               return_value=_db_with_managed(True)):
        res = client.post("/api/v1/content/draft", json={"content_id": "cnt_x"})
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "STUDIO_MANAGED_CONTENT"


def test_update_not_blocked_when_unmanaged():
    with patch("app.domains.content.routes.content.get_db",
               return_value=_db_with_managed(False)), \
         patch("app.domains.content.routes.content.get_content_service") as svc:
        svc.return_value.update_content.return_value = []
        res = client.patch("/api/v1/content/cnt_x", json={"title": "정상 수정"})
    assert res.status_code == 200

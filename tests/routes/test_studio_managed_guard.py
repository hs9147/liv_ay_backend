"""A-4 단일 원본 — managed_by_studio 콘텐츠의 앱 편집 경로(도서관 카드·설정·다시 짓기) 서버 차단."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.entrypoints.app_api import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def auth():
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(uid="test_user", email="t@t.co")
    yield
    app.dependency_overrides.clear()


def _db_with_managed(managed: bool):
    db = MagicMock()
    doc = MagicMock()
    doc.exists = True
    doc.to_dict.return_value = {"managed_by_studio": managed}
    db.collection.return_value.document.return_value.get.return_value = doc
    return db


@pytest.mark.parametrize("method,path,body", [
    ("patch", "/api/v1/canon/contents/cnt_x/settings", {"title": "변경 시도"}),
    ("patch", "/api/v1/canon/contents/cnt_x/characters/c1", {"description": "x"}),
    ("post", "/api/v1/canon/contents/cnt_x/build", None),
])
def test_app_edits_are_blocked_for_studio_managed_content(method, path, body):
    with patch("app.core.firebase.get_db", return_value=_db_with_managed(True)):
        res = getattr(client, method)(path, **({"json": body} if body is not None else {}))
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "STUDIO_MANAGED_CONTENT"


def test_unmanaged_content_passes_the_guard():
    svc = MagicMock()
    with patch("app.core.firebase.get_db", return_value=_db_with_managed(False)), \
         patch("app.domains.canon.routes.get_contents", return_value=svc), \
         patch("app.domains.canon.routes.moderate") as mod:
        mod.return_value = None

        async def ok(*a, **k):
            return None
        mod.side_effect = ok
        res = client.patch("/api/v1/canon/contents/cnt_x/settings", json={"start_chapter": 2})
    assert res.status_code == 200
    svc.update_settings.assert_called_once_with("test_user", "cnt_x", start_chapter=2)

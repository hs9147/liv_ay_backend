"""studio-api 라우트 테스트.

- NFR-8: free 계정 토큰으로 전 studio 라우트 403 (라우트 자동 열거 — 신규 라우트가
  게이트 없이 추가되면 이 테스트가 실패한다)
- A-1/A-2: 만료 Pro는 읽기 전용 (조회 200, 쓰기 403 STUDIO_SUBSCRIPTION_EXPIRED)
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.entrypoints.studio_api import app

client = TestClient(app)

FREE_SUB = {"plan": "free", "started_at": None, "expires_at": None}
ACTIVE_PRO_SUB = {"plan": "pro", "expires_at": datetime.now(timezone.utc) + timedelta(days=30)}
EXPIRED_PRO_SUB = {"plan": "pro", "expires_at": datetime.now(timezone.utc) - timedelta(days=1)}

PROJECT_DOC = {
    "project_id": "prj_abc",
    "owner_uid": "test_user",
    "title_i18n": {"ko": "테스트"},
    "description_i18n": {},
    "primary_locale": "ko",
    "status": "active",
    "node_count": {},
    "published_contents": [],
    "created_at": datetime.now(timezone.utc),
    "updated_at": datetime.now(timezone.utc),
}


def override_get_current_user():
    return AuthenticatedUser(uid="test_user", email="test@test.com")


@pytest.fixture(autouse=True)
def setup_dependencies():
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.clear()


def _mock_db_with_subscription(sub: dict) -> MagicMock:
    db = MagicMock()
    user_doc = MagicMock()
    user_doc.exists = True
    user_doc.to_dict.return_value = {"subscription": sub}
    db.collection.return_value.document.return_value.get.return_value = user_doc
    return db


def _studio_routes() -> list[tuple[str, str]]:
    routes = []
    for r in app.routes:
        if isinstance(r, APIRoute) and r.path.startswith("/api/v1/studio"):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                routes.append((r.path, m))
    assert routes, "studio 라우트가 하나도 없습니다"
    return routes


# ── NFR-8: free 계정은 전 라우트 403 ─────────────────────────

@pytest.mark.parametrize("path,method", _studio_routes())
def test_free_user_gets_403_on_every_studio_route(path, method):
    with patch(
        "app.domains.studio.deps.get_db",
        return_value=_mock_db_with_subscription(FREE_SUB),
    ):
        url = path.replace("{project_id}", "prj_x")
        res = client.request(method, url, json={})
    assert res.status_code == 403, f"{method} {path} → {res.status_code}"
    assert res.json()["detail"]["code"] == "STUDIO_PRO_REQUIRED"


def test_user_doc_missing_is_403():
    db = MagicMock()
    user_doc = MagicMock()
    user_doc.exists = False
    db.collection.return_value.document.return_value.get.return_value = user_doc
    with patch("app.domains.studio.deps.get_db", return_value=db):
        res = client.get("/api/v1/studio/projects")
    assert res.status_code == 403


# ── A-2 ①: 만료 Pro는 읽기 전용 ──────────────────────────────

def test_expired_pro_can_read():
    with patch(
        "app.domains.studio.deps.get_db",
        return_value=_mock_db_with_subscription(EXPIRED_PRO_SUB),
    ), patch("app.domains.studio.routes.projects.get_project_service") as mock_svc:
        mock_svc.return_value.list_projects.return_value = [PROJECT_DOC]
        res = client.get("/api/v1/studio/projects")
    assert res.status_code == 200
    assert res.json()[0]["project_id"] == "prj_abc"


def test_expired_pro_cannot_write():
    with patch(
        "app.domains.studio.deps.get_db",
        return_value=_mock_db_with_subscription(EXPIRED_PRO_SUB),
    ):
        res = client.post("/api/v1/studio/projects", json={"title_i18n": {"ko": "새 프로젝트"}})
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "STUDIO_SUBSCRIPTION_EXPIRED"


# ── 유효 Pro: CRUD 동작 ──────────────────────────────────────

def _as_active_pro():
    return patch(
        "app.domains.studio.deps.get_db",
        return_value=_mock_db_with_subscription(ACTIVE_PRO_SUB),
    )


def test_create_project_success():
    with _as_active_pro(), patch(
        "app.domains.studio.routes.projects.get_project_service"
    ) as mock_svc:
        mock_svc.return_value.create_project.return_value = PROJECT_DOC
        res = client.post("/api/v1/studio/projects", json={"title_i18n": {"ko": "테스트"}})
    assert res.status_code == 201
    assert res.json()["project_id"] == "prj_abc"


def test_create_project_invalid_locale_key_is_422():
    with _as_active_pro():
        res = client.post("/api/v1/studio/projects", json={"title_i18n": {"fr": "titre"}})
    assert res.status_code == 422


def test_get_project_not_found_is_404():
    from app.core.errors import AppError

    with _as_active_pro(), patch(
        "app.domains.studio.routes.projects.get_project_service"
    ) as mock_svc:
        mock_svc.return_value.get_project.side_effect = AppError("STUDIO_PROJECT_NOT_FOUND")
        res = client.get("/api/v1/studio/projects/prj_none")
    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "STUDIO_PROJECT_NOT_FOUND"


def test_get_other_users_project_is_403():
    from app.core.errors import AppPermissionError

    with _as_active_pro(), patch(
        "app.domains.studio.routes.projects.get_project_service"
    ) as mock_svc:
        mock_svc.return_value.get_project.side_effect = AppPermissionError("ACCESS_DENIED")
        res = client.get("/api/v1/studio/projects/prj_abc")
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "ACCESS_DENIED"


def test_delete_without_confirm_is_400():
    with _as_active_pro():
        res = client.delete("/api/v1/studio/projects/prj_abc")
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "STUDIO_DELETE_CONFIRM_REQUIRED"


def test_delete_with_confirm_succeeds():
    with _as_active_pro(), patch(
        "app.domains.studio.routes.projects.get_project_service"
    ) as mock_svc:
        res = client.delete("/api/v1/studio/projects/prj_abc?confirm=true")
    assert res.status_code == 200
    mock_svc.return_value.delete_project.assert_called_once_with("test_user", "prj_abc")


# ── 게이트 밖 라우트 ─────────────────────────────────────────

def test_health_requires_no_auth():
    app.dependency_overrides.clear()
    res = client.get("/health")
    assert res.status_code == 200

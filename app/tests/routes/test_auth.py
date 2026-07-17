import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock

# Mock firebase and dependencies before importing anything else
import sys
sys.modules['firebase_admin'] = MagicMock()
sys.modules['firebase_admin.auth'] = MagicMock()
sys.modules['firebase_admin.firestore'] = MagicMock()
sys.modules['google.cloud.firestore'] = MagicMock()

from app.entrypoints.app_api import app
from app.domains.trust.routes.auth import get_current_user
from app.core.dependencies import AuthenticatedUser
from app.shared.user_service import NicknameTakenError, AgeRestrictionError

client = TestClient(app)

def mock_get_current_user():
    return AuthenticatedUser(
        uid="test_uid",
        email="test@example.com",
        sign_in_provider="password"
    )

@pytest.fixture(autouse=True)
def clean_overrides():
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = mock_get_current_user
    yield
    app.dependency_overrides.clear()

@patch('app.domains.trust.routes.auth.get_user_service')
def test_register_success(mock_get_svc):
    mock_svc = MagicMock()
    mock_svc.create_user_profile.return_value = {
        "uid": "test_uid",
        "nickname": "test_nick",
        "credits": {"coin": 100, "gem": 0}
    }
    mock_get_svc.return_value = mock_svc

    response = client.post("/api/v1/auth/register", json={"nickname": "test_nick"})

    assert response.status_code == 200
    assert response.json() == {
        "uid": "test_uid",
        "nickname": "test_nick",
        "coin": 100,
        "gem": 0
    }
    # Check that create_user_profile was called instead of register
    mock_svc.create_user_profile.assert_called_once()

@patch('app.domains.trust.routes.auth.get_user_service')
def test_register_nickname_taken(mock_get_svc):
    mock_svc = MagicMock()
    mock_svc.create_user_profile.side_effect = NicknameTakenError("NICKNAME_TAKEN")
    mock_get_svc.return_value = mock_svc

    response = client.post("/api/v1/auth/register", json={"nickname": "test_nick"})

    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "NICKNAME_TAKEN", "params": {}}}
    mock_svc.create_user_profile.assert_called_once()

@patch('app.domains.trust.routes.auth.get_user_service')
def test_register_age_restriction(mock_get_svc):
    mock_svc = MagicMock()
    mock_svc.create_user_profile.side_effect = AgeRestrictionError()
    mock_get_svc.return_value = mock_svc

    response = client.post("/api/v1/auth/register", json={"nickname": "test_nick"})

    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "AGE_RESTRICTION", "params": {}}}
    mock_svc.create_user_profile.assert_called_once()

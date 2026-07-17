import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

from app.entrypoints.app_api import app
from app.core.dependencies import AuthenticatedUser, get_current_user

client = TestClient(app)

def override_get_current_user():
    return AuthenticatedUser(uid="test_user", email="test@test.com")

@pytest.fixture(autouse=True)
def setup_dependencies():
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.clear()

@patch("app.domains.game.routes.game.get_game_service")
def test_delete_session_success(mock_get_game_service):
    # Setup mock for happy path
    mock_service_instance = mock_get_game_service.return_value
    mock_service_instance.delete_session.return_value = None

    # Call endpoint
    response = client.delete("/api/v1/game/sessions/session_123")

    # Assert
    assert response.status_code == 200
    assert response.json() == {"message": "세션이 삭제되었습니다."}
    mock_service_instance.delete_session.assert_called_once_with("test_user", "session_123")

@patch("app.domains.game.routes.game.get_game_service")
def test_delete_session_permission_error(mock_get_game_service):
    # Setup mock to raise PermissionError
    mock_service_instance = mock_get_game_service.return_value
    mock_service_instance.delete_session.side_effect = PermissionError("Not authorized to delete this session")

    # Call endpoint
    response = client.delete("/api/v1/game/sessions/session_123")

    # Assert
    assert response.status_code == 403
    assert response.json() == {"detail": "Not authorized to delete this session"}
    mock_service_instance.delete_session.assert_called_once_with("test_user", "session_123")

@patch("app.domains.game.routes.game.get_game_service")
def test_delete_session_value_error(mock_get_game_service):
    # Setup mock to raise ValueError
    mock_service_instance = mock_get_game_service.return_value
    mock_service_instance.delete_session.side_effect = ValueError("Session not found")

    # Call endpoint
    response = client.delete("/api/v1/game/sessions/session_123")

    # Assert
    assert response.status_code == 404
    assert response.json() == {"detail": "Session not found"}
    mock_service_instance.delete_session.assert_called_once_with("test_user", "session_123")

import pytest
from fastapi.testclient import TestClient
from app.entrypoints.app_api import app
from app.core.dependencies import get_current_user

client = TestClient(app)

def override_get_current_user():
    class DummyUser:
        uid = "test_user_id"
    return DummyUser()

@pytest.fixture(autouse=True)
def setup_dependencies():
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.clear()

def test_apply_media_value_error_handling(mocker):
    # Mock firebase initialization to avoid initialization errors
    mocker.patch("app.core.firebase.init_firebase")
    mocker.patch("app.domains.media.routes.media.get_db")

    # ImageGenService is imported directly locally inside the function
    # `from app.domains.media.services.image_gen_service import ImageGenService`
    # so we must patch it at its origin
    mock_svc_cls = mocker.patch("app.domains.media.services.image_gen_service.ImageGenService")
    mock_svc_instance = mock_svc_cls.return_value

    err = ValueError("Regular ValueError")
    mock_svc_instance.apply_media.side_effect = err

    # Note the URL uses /api/v1 due to main.py app.include_router prefix
    response = client.post("/api/v1/media/test_media_id/apply", json={})

    assert response.status_code == 400
    assert response.json()["detail"] == "Regular ValueError"

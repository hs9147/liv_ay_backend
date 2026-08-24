import pytest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.entrypoints.media_api import app  # media 라우트는 media-api가 가진다
from app.core.dependencies import get_current_user
from app.domains.media.routes.image import get_image_service, router
from app.models.image import ImageStyle

# Mock User
class MockUser:
    uid = "test_user_id"

def override_get_current_user():
    return MockUser()

@pytest.fixture(autouse=True)
def setup_dependencies():
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.pop(get_current_user, None)


client = TestClient(app)

class MockValueError(ValueError):
    def __init__(self, code=None, **params):
        self.code = code
        self.params = params
        super().__init__(f"Error {code}")


def test_generate_character_insufficient_gem_balance():
    mock_svc = AsyncMock()
    mock_svc.generate_character.side_effect = MockValueError(
        code="INSUFFICIENT_GEM_BALANCE"
    )

    with patch("app.domains.media.routes.image.get_image_service", return_value=mock_svc):
        response = client.post(
            "/api/v1/image/generate/character",
            json={
                "content_id": "content_123",
                "character_id": "char_123",
                "style": "anime"
            }
        )

        assert response.status_code == 402
        assert response.json()["detail"]["code"] == "INSUFFICIENT_GEM_BALANCE"


def test_generate_character_insufficient_coin_balance():
    mock_svc = AsyncMock()
    mock_svc.generate_character.side_effect = MockValueError(
        code="INSUFFICIENT_COIN_BALANCE"
    )

    with patch("app.domains.media.routes.image.get_image_service", return_value=mock_svc):
        response = client.post(
            "/api/v1/image/generate/character",
            json={
                "content_id": "content_123",
                "character_id": "char_123",
                "style": "anime"
            }
        )

        assert response.status_code == 402
        assert response.json()["detail"]["code"] == "INSUFFICIENT_COIN_BALANCE"


def test_generate_character_other_value_error():
    mock_svc = AsyncMock()
    mock_svc.generate_character.side_effect = MockValueError(
        code="INVALID_PARAMS"
    )
    with patch("app.domains.media.routes.image.get_image_service", return_value=mock_svc):
        response = client.post(
            "/api/v1/image/generate/character",
            json={
                "content_id": "content_123",
                "character_id": "char_123",
                "style": "anime"
            }
        )

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_PARAMS"


def test_generate_character_value_error_no_code():
    mock_svc = AsyncMock()
    mock_svc.generate_character.side_effect = ValueError(
        "Some generic error"
    )
    with patch("app.domains.media.routes.image.get_image_service", return_value=mock_svc):
        response = client.post(
            "/api/v1/image/generate/character",
            json={
                "content_id": "content_123",
                "character_id": "char_123",
                "style": "anime"
            }
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "Some generic error"


def test_generate_character_closeup_insufficient_gem_balance():
    mock_svc = AsyncMock()
    mock_svc.generate_character_closeup.side_effect = MockValueError(
        code="INSUFFICIENT_GEM_BALANCE"
    )

    with patch("app.domains.media.routes.image.get_image_service", return_value=mock_svc):
        response = client.post(
            "/api/v1/image/generate/character/closeup",
            json={
                "content_id": "content_123",
                "character_id": "char_123",
                "style": "anime"
            }
        )

        assert response.status_code == 402
        assert response.json()["detail"]["code"] == "INSUFFICIENT_GEM_BALANCE"


def test_generate_character_closeup_other_value_error():
    mock_svc = AsyncMock()
    mock_svc.generate_character_closeup.side_effect = MockValueError(
        code="INVALID_PARAMS"
    )

    with patch("app.domains.media.routes.image.get_image_service", return_value=mock_svc):
        response = client.post(
            "/api/v1/image/generate/character/closeup",
            json={
                "content_id": "content_123",
                "character_id": "char_123",
                "style": "anime"
            }
        )

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_PARAMS"

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock
from app.entrypoints.app_api import app
from app.core.dependencies import get_current_user, AuthenticatedUser
from app.domains.content.routes import content_stream
import time
import asyncio

client = TestClient(app)

@pytest.fixture(autouse=True)
def setup_dependencies():
    def override_get_current_user():
        return AuthenticatedUser(uid="test_user", email="test@test.com")
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.pop(get_current_user, None)

def test_get_extraction_progress_not_found():
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_owner["test_content"] = "other_user"

    # Act
    response = client.get("/api/v1/content/test_content/extraction/progress")

    # Assert
    assert response.status_code == 404
    assert response.json()["detail"] == "Extraction not found"

@pytest.mark.asyncio
async def test_get_extraction_progress_immediate_result():
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_progress.clear()

    content_stream._extraction_owner["test_content"] = "test_user"
    content_stream._extraction_progress["test_content"] = {"type": "result", "status": "done"}

    # Act
    from httpx import AsyncClient, ASGITransport
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/api/v1/content/test_content/extraction/progress")

    # Assert
    assert response.status_code == 200
    assert response.json() == {"type": "result", "status": "done"}

@pytest.mark.asyncio
async def test_get_extraction_progress_timeout():
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_progress.clear()

    content_stream._extraction_owner["test_content"] = "test_user"
    content_stream._extraction_progress["test_content"] = {"type": "progress", "stage": "start"}

    # Act
    from httpx import AsyncClient, ASGITransport

    with patch("time.monotonic") as mock_time:
        current_time = 0.0
        def time_side_effect():
            nonlocal current_time
            current_time += 100.0
            return current_time

        mock_time.side_effect = time_side_effect

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            response = await ac.get("/api/v1/content/test_content/extraction/progress")

    # Assert
    assert response.status_code == 200
    assert response.json() == {"type": "progress", "stage": "start"}

@pytest.mark.asyncio
async def test_get_extraction_progress_timeout_no_current():
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_progress.clear()

    content_stream._extraction_owner["test_content"] = "test_user"

    # Act
    from httpx import AsyncClient, ASGITransport

    with patch("time.monotonic") as mock_time:
        current_time = 0.0
        def time_side_effect():
            nonlocal current_time
            current_time += 100.0
            return current_time

        mock_time.side_effect = time_side_effect

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            response = await ac.get("/api/v1/content/test_content/extraction/progress")

    # Assert
    assert response.status_code == 200
    assert response.json() == {
        "type": "progress", "stage": "scene_extraction",
        "accumulated_chars": 0, "total_chars": 0,
    }

@pytest.mark.asyncio
async def test_get_extraction_progress_change_while_polling():
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_progress.clear()

    content_stream._extraction_owner["test_content"] = "test_user"
    content_stream._extraction_progress["test_content"] = {"type": "progress", "stage": "start"}

    # Act
    from httpx import AsyncClient, ASGITransport

    # Instead of patching dict.get, we can patch asyncio.sleep to change the dict
    async def mock_sleep_side_effect(delay):
        content_stream._extraction_progress["test_content"] = {"type": "result", "status": "success"}

    with patch("asyncio.sleep", side_effect=mock_sleep_side_effect) as mock_sleep:
        with patch("time.monotonic", return_value=0.0):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                response = await ac.get("/api/v1/content/test_content/extraction/progress")

    # Assert
    assert response.status_code == 200
    assert response.json() == {"type": "result", "status": "success"}
    mock_sleep.assert_called_once_with(content_stream._LONG_POLL_CHECK_INTERVAL)

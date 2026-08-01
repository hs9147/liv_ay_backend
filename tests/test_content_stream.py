import pytest
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, patch, MagicMock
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
    """인메모리 소유자가 아니면 Firestore를 확인하고, 거기에도 없으면 404.

    (인스턴스 재시작이나 다른 인스턴스에서 진행 중인 경우를 살리기 위해 폴백이
    생겼다. 폴백이 문서를 못 찾는 경로가 곧 404다.)
    """
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_owner["test_content"] = "other_user"

    missing_doc = MagicMock()
    missing_doc.exists = False

    # Act
    with patch.object(content_stream, "get_db") as mock_get_db:
        mock_get_db.return_value.collection.return_value.document.return_value.get.return_value = missing_doc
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
    """클라이언트가 이미 본 _seq를 보내면, 그보다 새 이벤트가 생길 때까지 기다렸다 반환한다."""
    # Arrange
    content_stream._extraction_owner.clear()
    content_stream._extraction_progress.clear()

    content_stream._extraction_owner["test_content"] = "test_user"
    # 클라이언트가 마지막으로 본 이벤트(_seq=3) — 이 값을 since_seq로 되돌려 보낸다.
    content_stream._extraction_progress["test_content"] = {"type": "progress", "stage": "start", "_seq": 3}

    # Act
    from httpx import AsyncClient, ASGITransport

    # Instead of patching dict.get, we can patch asyncio.sleep to change the dict
    async def mock_sleep_side_effect(delay):
        content_stream._extraction_progress["test_content"] = {"type": "result", "status": "success"}

    with patch("asyncio.sleep", side_effect=mock_sleep_side_effect) as mock_sleep:
        with patch("time.monotonic", return_value=0.0):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                response = await ac.get(
                    "/api/v1/content/test_content/extraction/progress", params={"since_seq": 3}
                )

    # Assert
    assert response.status_code == 200
    assert response.json() == {"type": "result", "status": "success"}
    mock_sleep.assert_called_once_with(content_stream._LONG_POLL_CHECK_INTERVAL)


@pytest.mark.asyncio
async def test_get_extraction_progress_returns_an_event_the_client_has_not_seen():
    """반대 경우: 클라이언트가 못 본 _seq가 이미 있으면 기다리지 않고 즉시 반환한다.

    두 폴링 사이에 순간적으로 지나간 단계가 유실되지 않게 하는 것이 _seq의 목적이다.
    """
    content_stream._extraction_owner.clear()
    content_stream._extraction_progress.clear()
    content_stream._extraction_owner["test_content"] = "test_user"
    content_stream._extraction_progress["test_content"] = {"type": "progress", "stage": "start", "_seq": 4}

    from httpx import AsyncClient, ASGITransport

    with patch("asyncio.sleep", new=AsyncMock()) as mock_sleep:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            response = await ac.get(
                "/api/v1/content/test_content/extraction/progress", params={"since_seq": 3}
            )

    assert response.json() == {"type": "progress", "stage": "start", "_seq": 4}
    mock_sleep.assert_not_called()

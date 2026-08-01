import pytest
from fastapi import Request, FastAPI
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock

# Import the app and settings to configure for testing
from app.entrypoints.app_api import app

client = TestClient(app)

# Dummy endpoints for testing - using a specific prefix to avoid conflicts with actual routes
@app.post("/test/idempotent/next")
async def dummy_idempotent_post():
    return {"status": "success", "data": "dummy"}

@app.post("/test/idempotent/error")
async def dummy_error_post():
    from fastapi import HTTPException
    raise HTTPException(status_code=400, detail="Error")

@app.get("/test/idempotent/next")
async def dummy_idempotent_get():
    return {"status": "success", "data": "dummy_get"}

@app.post("/test/other")
async def dummy_non_idempotent_post():
    return {"status": "success", "data": "other"}


# Override the _is_idempotent_path to match our test paths
@pytest.fixture(autouse=True)
def mock_is_idempotent_path(mocker):
    def fake_is_idempotent(path: str) -> bool:
        return path.startswith("/test/idempotent/")
    mocker.patch("app.entrypoints.app_api._is_idempotent_path", side_effect=fake_is_idempotent)

def test_no_idempotency_key(mocker):
    """Test that a request without an Idempotency-Key header is processed normally."""
    mock_get_cached = mocker.patch("app.entrypoints.app_api.get_cached_response")

    response = client.post("/test/idempotent/next")

    assert response.status_code == 200
    assert response.json() == {"status": "success", "data": "dummy"}
    mock_get_cached.assert_not_called()

def test_non_post_method(mocker):
    """Test that a non-POST request is processed normally even with Idempotency-Key."""
    mock_get_cached = mocker.patch("app.entrypoints.app_api.get_cached_response")

    response = client.get("/test/idempotent/next", headers={"Idempotency-Key": "test-key"})

    assert response.status_code == 200
    assert response.json() == {"status": "success", "data": "dummy_get"}
    mock_get_cached.assert_not_called()

def test_non_idempotent_path(mocker):
    """Test that a non-idempotent path is processed normally even with Idempotency-Key."""
    mock_get_cached = mocker.patch("app.entrypoints.app_api.get_cached_response")

    response = client.post("/test/other", headers={"Idempotency-Key": "test-key"})

    assert response.status_code == 200
    assert response.json() == {"status": "success", "data": "other"}
    mock_get_cached.assert_not_called()

def test_cache_hit(mocker):
    """Test that a cached response is returned when Idempotency-Key matches and cache exists."""
    mock_get_db = mocker.patch("app.entrypoints.app_api.get_db")
    mock_db = MagicMock()
    mock_get_db.return_value = mock_db

    mock_get_cached = mocker.patch("app.entrypoints.app_api.get_cached_response")
    cached_data = {
        "status_code": 201,
        "body": {"status": "cached", "data": "old_data"}
    }
    mock_get_cached.return_value = cached_data

    mock_save_cached = mocker.patch("app.entrypoints.app_api.save_cached_response")

    response = client.post("/test/idempotent/next", headers={"Idempotency-Key": "test-key"})

    assert response.status_code == 201
    assert response.json() == {"status": "cached", "data": "old_data"}
    mock_get_cached.assert_called_once_with(mock_db, "test-key")
    mock_save_cached.assert_not_called()

def test_cache_miss_success(mocker):
    """Test that a cache miss on an idempotent request executes normally and saves the result."""
    mock_get_db = mocker.patch("app.entrypoints.app_api.get_db")
    mock_db = MagicMock()
    mock_get_db.return_value = mock_db

    mock_get_cached = mocker.patch("app.entrypoints.app_api.get_cached_response")
    mock_get_cached.return_value = None

    mock_save_cached = mocker.patch("app.entrypoints.app_api.save_cached_response")

    response = client.post("/test/idempotent/next", headers={"Idempotency-Key": "test-key"})

    assert response.status_code == 200
    assert response.json() == {"status": "success", "data": "dummy"}
    mock_get_cached.assert_called_once_with(mock_db, "test-key")
    # endpoint는 어느 라우트의 응답을 캐시했는지 남기려고 나중에 추가된 인자다.
    mock_save_cached.assert_called_once_with(
        mock_db, "test-key", 200, {"status": "success", "data": "dummy"}, endpoint="/test/idempotent/next"
    )

def test_cache_miss_error(mocker):
    """Test that a cache miss on an idempotent request that returns an error does not save the result."""
    mock_get_db = mocker.patch("app.entrypoints.app_api.get_db")
    mock_db = MagicMock()
    mock_get_db.return_value = mock_db

    mock_get_cached = mocker.patch("app.entrypoints.app_api.get_cached_response")
    mock_get_cached.return_value = None

    mock_save_cached = mocker.patch("app.entrypoints.app_api.save_cached_response")

    response = client.post("/test/idempotent/error", headers={"Idempotency-Key": "test-key"})

    assert response.status_code == 400
    mock_get_cached.assert_called_once_with(mock_db, "test-key")
    mock_save_cached.assert_not_called()

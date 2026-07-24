import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone
import app.core.idempotency
from app.core.idempotency import (
    save_cached_response,
    _validate_response_schema,
    _COLLECTION,
    _TTL_SECONDS,
)

@pytest.fixture
def mock_db():
    db = MagicMock()
    # db.collection().document().set()
    collection_mock = MagicMock()
    document_mock = MagicMock()
    db.collection.return_value = collection_mock
    collection_mock.document.return_value = document_mock
    return db

def test_save_cached_response_happy_path(mock_db):
    key = "test_key"
    status_code = 200
    body = {"message": "success"}

    # Mock _now() to return a fixed datetime to check the data dict
    fixed_now = datetime(2023, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    with patch("app.core.idempotency._now", return_value=fixed_now):
        save_cached_response(mock_db, key, status_code, body, endpoint="/api/v1/test")

    mock_db.collection.assert_called_once_with(_COLLECTION)
    mock_db.collection().document.assert_called_once_with(key)

    # Verify set was called with the correct data
    set_call_args = mock_db.collection().document().set.call_args[0][0]
    assert set_call_args["status_code"] == status_code
    assert set_call_args["body"] == body
    assert set_call_args["created_at"] == fixed_now
    assert set_call_args["endpoint"] == "/api/v1/test"

    # Calculate expected expires_at from fixed_now and TTL
    from datetime import timedelta
    expected_expires = fixed_now + timedelta(seconds=_TTL_SECONDS)
    assert set_call_args["expires_at"] == expected_expires

def test_save_cached_response_empty_key(mock_db):
    save_cached_response(mock_db, "", 200, {})
    save_cached_response(mock_db, None, 200, {})

    mock_db.collection.assert_not_called()

def test_save_cached_response_db_exception(mock_db):
    key = "test_key"
    status_code = 500
    body = {"error": "internal error"}

    mock_db.collection.side_effect = Exception("DB Connection Error")

    with patch("app.core.idempotency.logger.warning") as mock_logger_warning:
        save_cached_response(mock_db, key, status_code, body, endpoint="/api/v1/test")

        mock_logger_warning.assert_called_once()
        assert "Idempotency cache write failed: DB Connection Error" in mock_logger_warning.call_args[0][0]


def test_validate_response_schema_game_start():
    """게임 시작 응답 검증 테스트"""
    # 성공 케이스
    assert _validate_response_schema({"session_id": "abc123"}, "/api/v1/game/start")
    assert _validate_response_schema({"session_id": "abc", "scene": {}}, "/api/v1/game/start")

    # 실패 케이스
    assert not _validate_response_schema({"message": "ok"}, "/api/v1/game/start")

    # 에러 응답은 통과
    assert _validate_response_schema({"error": "something"}, "/api/v1/game/start")
    assert _validate_response_schema({"blocked": True}, "/api/v1/game/start")


def test_validate_response_schema_next_scene():
    """다음 장면 응답 검증 테스트"""
    # 성공 케이스
    assert _validate_response_schema({"scene": {}, "turn_count": 1}, "/api/v1/game/next")
    assert _validate_response_schema({"waiting": True}, "/api/v1/game/next")

    # 실패 케이스
    assert not _validate_response_schema({"message": "processing"}, "/api/v1/game/next")


def test_validate_response_schema_multi_action():
    """멀티 액션 응답 검증 테스트"""
    # 성공 케이스
    assert _validate_response_schema({"waiting": True}, "/api/v1/multi/instance/party/next")
    assert _validate_response_schema({"queued": True}, "/api/v1/multi/instance/party/next")

    # 실패 케이스 (waiting도 queued도 없음)
    assert not _validate_response_schema({"message": "ok"}, "/api/v1/multi/instance/party/next")


def test_validate_response_schema_non_dict():
    """비-dict 응답은 검증 통과"""
    assert _validate_response_schema("string response", "/api/v1/game/start")
    assert _validate_response_schema(123, "/api/v1/game/next")
    assert _validate_response_schema(None, "/api/v1/multi/room")


def test_validate_response_schema_unknown_endpoint():
    """매핑에 없는 엔드포인트는 통과"""
    assert _validate_response_schema({"anything": "goes"}, "/api/v1/unknown/endpoint")

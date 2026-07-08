import pytest
from unittest.mock import MagicMock
from datetime import datetime, timedelta, timezone
from app.core.idempotency import get_cached_response, _COLLECTION

# Helper for UTC now since it is mocked inside or we just mock the return of doc data
def _mock_now():
    return datetime.now(timezone.utc)

@pytest.fixture
def mock_db():
    return MagicMock()

def test_get_cached_response_empty_key(mock_db):
    assert get_cached_response(mock_db, "") is None
    assert get_cached_response(mock_db, None) is None

def test_get_cached_response_not_exists(mock_db):
    key = "test_key"
    mock_doc = MagicMock()
    mock_doc.exists = False

    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

    assert get_cached_response(mock_db, key) is None
    mock_db.collection.assert_called_once_with(_COLLECTION)
    mock_db.collection.return_value.document.assert_called_once_with(key)

def test_get_cached_response_expired(mock_db):
    key = "test_key"
    mock_doc = MagicMock()
    mock_doc.exists = True

    # Set expires_at in the past
    past_time = _mock_now() - timedelta(seconds=10)
    mock_doc.to_dict.return_value = {
        "status_code": 200,
        "body": {"message": "ok"},
        "expires_at": past_time
    }

    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

    assert get_cached_response(mock_db, key) is None

def test_get_cached_response_valid(mock_db):
    key = "test_key"
    mock_doc = MagicMock()
    mock_doc.exists = True

    # Set expires_at in the future
    future_time = _mock_now() + timedelta(seconds=100)
    mock_doc.to_dict.return_value = {
        "status_code": 201,
        "body": {"data": "test"},
        "expires_at": future_time
    }

    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

    result = get_cached_response(mock_db, key)
    assert result == {"status_code": 201, "body": {"data": "test"}}

def test_get_cached_response_no_expiration(mock_db):
    key = "test_key"
    mock_doc = MagicMock()
    mock_doc.exists = True

    # No expires_at field
    mock_doc.to_dict.return_value = {
        "status_code": 200,
        "body": {"message": "ok"}
    }

    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

    result = get_cached_response(mock_db, key)
    assert result == {"status_code": 200, "body": {"message": "ok"}}

def test_get_cached_response_exception(mock_db, caplog):
    key = "test_key"

    mock_db.collection.side_effect = Exception("Firestore error")

    result = get_cached_response(mock_db, key)
    assert result is None
    assert "Idempotency cache read failed: Firestore error" in caplog.text

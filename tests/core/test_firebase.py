from unittest.mock import patch, MagicMock
from app.core.firebase import get_db
import app.core.firebase as firebase_module
import pytest

@pytest.fixture(autouse=True)
def reset_db_state():
    """Reset the global _db state before and after each test."""
    original_db = firebase_module._db
    firebase_module._db = None
    yield
    firebase_module._db = original_db

@patch("app.core.firebase.firestore.client")
def test_get_db_singleton(mock_firestore_client):
    # Setup mock
    mock_db_instance = MagicMock()
    mock_firestore_client.return_value = mock_db_instance

    # Call get_db for the first time
    db1 = get_db()

    # Assert firestore.client was called once
    mock_firestore_client.assert_called_once()

    # Assert that the returned object is the one we mocked
    assert db1 is mock_db_instance

    # Call get_db for the second time
    db2 = get_db()

    # Assert firestore.client was still only called once
    mock_firestore_client.assert_called_once()

    # Assert both returned instances are the same
    assert db1 is db2

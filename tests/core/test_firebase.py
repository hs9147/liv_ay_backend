import pytest
from unittest.mock import patch, MagicMock
from app.core import firebase
from app.core.firebase import init_firebase, get_db, get_auth, get_bucket

@pytest.fixture(autouse=True)
def reset_firebase_globals():
    """Reset the global variables in app.core.firebase before and after each test."""
    # Store original values
    original_app = firebase._firebase_app
    original_db = firebase._db

    # Reset for test
    firebase._firebase_app = None
    firebase._db = None

    yield

    # Restore original values after test
    firebase._firebase_app = original_app
    firebase._db = original_db

@patch('app.core.firebase.credentials.ApplicationDefault')
@patch('app.core.firebase.firebase_admin.initialize_app')
def test_init_firebase(mock_initialize_app, mock_app_default):
    mock_cred = MagicMock()
    mock_app_default.return_value = mock_cred
    mock_app = MagicMock()
    mock_initialize_app.return_value = mock_app

    # First call: should initialize
    init_firebase()

    mock_app_default.assert_called_once()
    mock_initialize_app.assert_called_once_with(mock_cred, {
        "storageBucket": "test-bucket.appspot.com",
        "projectId": "test-project",
    })

    assert firebase._firebase_app == mock_app

    # Second call: should use singleton
    init_firebase()

    # Call counts should not increase
    mock_app_default.assert_called_once()
    mock_initialize_app.assert_called_once()
    assert firebase._firebase_app == mock_app


@patch('app.core.firebase.firestore.client')
def test_get_db(mock_firestore_client):
    mock_db = MagicMock()
    mock_firestore_client.return_value = mock_db

    # First call: should initialize client
    db1 = get_db()

    mock_firestore_client.assert_called_once()
    assert db1 == mock_db
    assert firebase._db == mock_db

    # Second call: should use singleton
    db2 = get_db()

    mock_firestore_client.assert_called_once()  # Call count shouldn't increase
    assert db2 == mock_db

def test_get_auth():
    # get_auth just returns the auth module directly
    assert get_auth() == firebase.auth

@patch('app.core.firebase.storage.bucket')
def test_get_bucket(mock_bucket):
    mock_b = MagicMock()
    mock_bucket.return_value = mock_b

    bucket = get_bucket()

    mock_bucket.assert_called_once()
    assert bucket == mock_b

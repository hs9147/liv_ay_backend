from unittest.mock import patch
from fastapi.testclient import TestClient
from app.entrypoints.app_api import app

def test_lifespan():
    """Test the lifespan context manager of the FastAPI app."""
    # We mock init_firebase to avoid actually initializing Firebase during the test
    with patch("app.entrypoints.app_api.init_firebase") as mock_init_firebase:
        # Using TestClient within a context block triggers the lifespan start/stop events
        with TestClient(app) as client:
            # Check that the mock was called exactly once during startup
            mock_init_firebase.assert_called_once()

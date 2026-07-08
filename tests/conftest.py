import os

# Set environment variables for testing BEFORE any app modules are imported
os.environ["GCP_PROJECT_ID"] = "test-project"
os.environ["GCS_BUCKET_NAME"] = "test-bucket"
os.environ["APP_ENV"] = "development"
os.environ["JWT_SECRET"] = "test-secret"

import pytest
from unittest.mock import patch, MagicMock

@pytest.fixture(autouse=True)
def mock_env_vars():
    # Just in case some tests need this fixture
    pass

import pytest
from unittest.mock import Mock, patch
from fastapi import HTTPException
from app.domains.content.routes.content_stream import _start_paid_extraction
from app.models.content import ContentStructureExtractRequest
from app.core.dependencies import AuthenticatedUser
from app.models.monitor import RequestType
from app.core.errors import AppError

@pytest.fixture
def mock_db():
    return Mock()

@pytest.fixture
def mock_user():
    return AuthenticatedUser(
        uid="test_user_id",
        email="test@example.com",
        is_admin=False
    )

@pytest.fixture
def mock_body():
    return ContentStructureExtractRequest(
        title="Test Title",
        synopsis="Test Synopsis",
        context="A" * 100,
        max_characters=10,
        max_events=10
    )

def test_start_paid_extraction_rate_limit_exceeded(mock_db, mock_user, mock_body):
    """
    Test that when MonitorService.check_and_increment raises a ValueError (or AppError),
    _start_paid_extraction catches it and raises an HTTPException with status 429.
    """
    # Create the error that would be raised by MonitorService
    limit_error = AppError("DAILY_USAGE_LIMIT_EXCEEDED", limit=20)

    with patch("app.shared.monitor_service.MonitorService") as MockMonitorService:
        mock_monitor_instance = Mock()
        mock_monitor_instance.check_and_increment.side_effect = limit_error
        MockMonitorService.return_value = mock_monitor_instance

        with pytest.raises(HTTPException) as exc_info:
            _start_paid_extraction(mock_db, mock_body, mock_user)

        assert exc_info.value.status_code == 429
        assert exc_info.value.detail == {"code": "DAILY_USAGE_LIMIT_EXCEEDED", "params": {"limit": 20}}
        mock_monitor_instance.check_and_increment.assert_called_once_with(mock_user.uid, RequestType.CONTENT_EXTRACT)

def test_start_paid_extraction_success_path(mock_db, mock_user, mock_body):
    """
    Test that if MonitorService.check_and_increment passes without raising an error,
    the function continues to the next step.
    """
    # Mocking db calls and ContentService to avoid executing actual logic beyond the rate limit check
    mock_db.collection.return_value.document.return_value.get.return_value.to_dict.return_value = {}

    with patch("app.shared.monitor_service.MonitorService") as MockMonitorService, \
         patch("app.domains.content.routes.content_stream._get_tier_limits") as mock_get_tier_limits, \
         patch("app.domains.content.routes.content_stream.ContentService") as MockContentService, \
         patch("app.shared.credit_engine.CreditEngine") as MockCreditEngine, \
         patch("app.domains.content.routes.content_stream.asyncio") as mock_asyncio:

        mock_monitor_instance = Mock()
        # Does not raise any exception
        mock_monitor_instance.check_and_increment.return_value = None
        MockMonitorService.return_value = mock_monitor_instance

        mock_get_tier_limits.return_value = {"max_characters": 10, "max_events": 10}

        mock_content_service_instance = Mock()
        mock_content_service_instance.prepare_extraction.return_value = ("fake_content_id", "fake_context_url")
        MockContentService.return_value = mock_content_service_instance

        mock_credit_instance = Mock()
        MockCreditEngine.return_value = mock_credit_instance

        # Call the function
        content_id, progress_queue = _start_paid_extraction(mock_db, mock_body, mock_user)

        # Verify the results
        assert content_id == "fake_content_id"
        assert progress_queue is not None
        mock_monitor_instance.check_and_increment.assert_called_once_with(mock_user.uid, RequestType.CONTENT_EXTRACT)

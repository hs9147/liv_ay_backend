import pytest
from fastapi import HTTPException
from unittest.mock import MagicMock, patch

from app.domains.trust.routes.auth import cancel_withdraw
from app.core.errors import AppError

@pytest.mark.asyncio
async def test_cancel_withdraw_error_handling():
    """
    Test cancel_withdraw error handling
    Verifies that ValueError and its subclasses are correctly translated to HTTPException
    with status code 400.
    """
    # Use MagicMock for current user to avoid needing to know the exact AuthenticatedUser signature
    mock_user = MagicMock(uid="test_uid")

    # Mock user service
    mock_svc = MagicMock()

    # Test 1: Standard ValueError
    mock_svc.cancel_withdraw.side_effect = ValueError("Some value error")

    with patch("app.domains.trust.routes.auth.get_user_service", return_value=mock_svc):
        with pytest.raises(HTTPException) as exc_info:
            await cancel_withdraw(current_user=mock_user)

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Some value error"

    # Test 2: AppError (inherits from ValueError)
    mock_svc.cancel_withdraw.side_effect = AppError("NO_WITHDRAW_REQUEST")

    with patch("app.domains.trust.routes.auth.get_user_service", return_value=mock_svc):
        with pytest.raises(HTTPException) as exc_info:
            await cancel_withdraw(current_user=mock_user)

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == {"code": "NO_WITHDRAW_REQUEST", "params": {}}

import pytest
from fastapi import HTTPException
from firebase_admin import auth

from app.core.dependencies import get_current_user, get_admin_user, AuthenticatedUser

@pytest.mark.asyncio
async def test_get_current_user_invalid_header_format():
    with pytest.raises(HTTPException) as exc_info:
        await get_current_user("InvalidTokenFormat")

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid authorization header format"

@pytest.mark.asyncio
async def test_get_current_user_token_errors(mocker):
    # Test ExpiredIdTokenError
    mocker.patch(
        "app.core.dependencies.auth.verify_id_token",
        side_effect=auth.ExpiredIdTokenError("token expired", None)
    )
    with pytest.raises(HTTPException) as exc_info:
        await get_current_user("Bearer expiredtoken")
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Token expired"

    # Test InvalidIdTokenError
    mocker.patch(
        "app.core.dependencies.auth.verify_id_token",
        side_effect=auth.InvalidIdTokenError("invalid token")
    )
    with pytest.raises(HTTPException) as exc_info:
        await get_current_user("Bearer invalidtoken")
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid token"

    # Test generic Exception
    mocker.patch(
        "app.core.dependencies.auth.verify_id_token",
        side_effect=Exception("Unknown error")
    )
    with pytest.raises(HTTPException) as exc_info:
        await get_current_user("Bearer sometoken")
    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Authentication failed"

@pytest.mark.asyncio
async def test_get_current_user_success_cases(mocker):
    # Success Case 1: Custom claim admin=True
    mocker.patch(
        "app.core.dependencies.auth.verify_id_token",
        return_value={"uid": "user1", "email": "user1@example.com", "admin": True}
    )
    user = await get_current_user("Bearer validtoken_admin")
    assert user.uid == "user1"
    assert user.email == "user1@example.com"
    assert user.is_admin is True

    # Success Case 2: Custom claim not set, fallback to DB
    # Standard user
    mock_db = mocker.MagicMock()
    mock_user_doc = mocker.MagicMock()
    mock_user_doc.exists = True
    mock_user_doc.to_dict.return_value = {"is_admin": False}
    mock_db.collection.return_value.document.return_value.get.return_value = mock_user_doc
    mocker.patch("app.core.dependencies.get_db", return_value=mock_db)

    mocker.patch(
        "app.core.dependencies.auth.verify_id_token",
        return_value={"uid": "user2"}
    )
    user = await get_current_user("Bearer validtoken_standard")
    assert user.uid == "user2"
    assert user.is_admin is False

    # DB Admin User
    mock_user_doc.to_dict.return_value = {"is_admin": True}
    user = await get_current_user("Bearer validtoken_dbadmin")
    assert user.is_admin is True

    # DB Suspended user
    mock_user_doc.to_dict.return_value = {"report_ban": {"permanent": True}}
    with pytest.raises(HTTPException) as exc_info:
        await get_current_user("Bearer validtoken_suspended")
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == {"code": "ACCOUNT_SUSPENDED", "params": {}}

@pytest.mark.asyncio
async def test_get_admin_user():
    # Success Case
    admin_user = AuthenticatedUser(uid="admin1", email="admin@test.com", is_admin=True)
    user = await get_admin_user(admin_user)
    assert user.uid == "admin1"
    assert user.is_admin is True

    # Forbidden Case
    standard_user = AuthenticatedUser(uid="user1", email="user@test.com", is_admin=False)
    with pytest.raises(HTTPException) as exc_info:
        await get_admin_user(standard_user)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Admin access required"

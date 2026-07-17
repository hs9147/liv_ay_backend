import pytest
from unittest.mock import patch
from fastapi import HTTPException
from app.domains.game.routes.multi import _handle

def test_handle_success():
    """Test happy path where function returns successfully."""
    def fn():
        return "success"

    result = _handle(fn)
    assert result == "success"

@patch('app.domains.game.routes.multi.error_detail')
def test_handle_permission_error(mock_error_detail):
    """Test PermissionError raising a 403 HTTPException."""
    mock_error_detail.return_value = "mocked error detail"

    def fn():
        raise PermissionError("not allowed")

    with pytest.raises(HTTPException) as excinfo:
        _handle(fn)

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail == "mocked error detail"
    mock_error_detail.assert_called_once()

@patch('app.domains.game.routes.multi.error_detail')
def test_handle_value_error_400(mock_error_detail):
    """Test ValueError without 'already' raising a 400 HTTPException."""
    mock_error_detail.return_value = "mocked error detail"

    def fn():
        raise ValueError("invalid input")

    with pytest.raises(HTTPException) as excinfo:
        _handle(fn)

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "mocked error detail"
    mock_error_detail.assert_called_once()

@patch('app.domains.game.routes.multi.error_detail')
def test_handle_value_error_already_409(mock_error_detail):
    """Test ValueError with 'already' raising a 409 HTTPException."""
    mock_error_detail.return_value = "mocked error detail"

    def fn():
        raise ValueError("User ALREADY exists")

    with pytest.raises(HTTPException) as excinfo:
        _handle(fn)

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail == "mocked error detail"
    mock_error_detail.assert_called_once()

def test_handle_unhandled_exception():
    """Test unhandled exceptions like RuntimeError are raised naturally."""
    def fn():
        raise RuntimeError("system error")

    with pytest.raises(RuntimeError, match="system error"):
        _handle(fn)

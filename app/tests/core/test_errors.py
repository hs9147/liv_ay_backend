import pytest
from app.core.errors import AppError, AppPermissionError, error_detail

def test_error_detail_with_app_error():
    """Test that error_detail correctly extracts code and params from an AppError."""
    e = AppError(code="test_error", param1="value1", param2=42)
    result = error_detail(e)
    assert result == {"code": "test_error", "params": {"param1": "value1", "param2": 42}}

def test_error_detail_with_app_permission_error():
    """Test that error_detail correctly extracts code and params from an AppPermissionError."""
    e = AppPermissionError(code="test_permission_error", role="admin")
    result = error_detail(e)
    assert result == {"code": "test_permission_error", "params": {"role": "admin"}}

def test_error_detail_with_standard_exception():
    """Test that error_detail falls back to str() for standard exceptions."""
    e = ValueError("Something went wrong")
    result = error_detail(e)
    assert result == "Something went wrong"

def test_error_detail_with_custom_exception_missing_params():
    """Test that error_detail handles objects with a code but no params attribute gracefully."""
    class CustomException(Exception):
        def __init__(self, code, message):
            self.code = code
            super().__init__(message)

    e = CustomException(code="custom_code", message="Custom error")
    result = error_detail(e)
    assert result == {"code": "custom_code", "params": {}}

"""
구조화된 에러 코드 예외.

기존 코드가 `except ValueError` / `except PermissionError`로 잡아 그대로
`detail=str(e)`에 실어 보내던 관례를 깨지 않기 위해, 두 예외를 각각 상속한다.
`code`는 프론트가 AppLocalizations로 매핑할 안정적인 식별자이고,
`params`는 코드에 필요한 동적 값(개수, 잔액 등)이다.
"""
from typing import Any


class AppError(ValueError):
    def __init__(self, code: str, **params: Any):
        self.code = code
        self.params = params
        super().__init__(code)


class AppPermissionError(PermissionError):
    def __init__(self, code: str, **params: Any):
        self.code = code
        self.params = params
        super().__init__(code)


def error_detail(e: Exception):
    """라우트에서 detail=str(e) 대신 사용. code가 있으면 구조화된 dict,
    없으면(마이그레이션 안 된 기존 예외) 기존처럼 문자열 그대로."""
    code = getattr(e, "code", None)
    if code is not None:
        return {"code": code, "params": getattr(e, "params", {})}
    return str(e)

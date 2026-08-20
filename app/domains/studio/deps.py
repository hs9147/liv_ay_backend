"""Studio 접근 게이트 (A-1) — 전 studio 라우트 공통 의존성.

- Studio 접근은 Pro 구독(`subscription.plan == "pro"`) 또는 pro_creator 등급
  (`creator_grade.grade == "pro_creator"`) 둘 중 하나.
- 구독은 만료가 있으므로 custom claim 캐싱 부적합 — 요청마다 Firestore 사용자 문서 조회.
- 만료 사용자는 읽기 전용 유지 (A-2 ①): 조회·다운로드 라우트는 require_studio_read,
  생성·편집·AI 생성·발행 라우트는 require_pro를 사용한다.
"""
from datetime import datetime, timezone

from fastapi import Depends, HTTPException

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.firebase import get_db


def _forbidden(code: str) -> HTTPException:
    return HTTPException(status_code=403, detail={"code": code, "params": {}})


def _load_user(uid: str) -> dict:
    doc = get_db().collection("users").document(uid).get()
    if not doc.exists:
        raise _forbidden("STUDIO_PRO_REQUIRED")
    return doc.to_dict() or {}


def _subscription(user: dict) -> dict:
    return user.get("subscription") or {}


def _is_pro_plan(user: dict) -> bool:
    """Pro 구독자, 또는 pro_creator 등급.

    등급은 구독과 다른 축이다 — 만료가 없고 정산 지위로 따로 부여된다. 구독 없는
    pro_creator는 여기를 통과한 뒤 만료 검사(_is_active)도 그냥 지난다.
    """
    if _subscription(user).get("plan") == "pro":
        return True
    grade = user.get("creator_grade")
    return isinstance(grade, dict) and grade.get("grade") == "pro_creator"


def _is_active(sub: dict) -> bool:
    expires_at = sub.get("expires_at")
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > datetime.now(timezone.utc)


async def require_studio_read(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """조회·다운로드 계열: Pro 구독 이력자(만료 포함)·pro_creator 통과."""
    user = _load_user(current_user.uid)
    if not _is_pro_plan(user):
        raise _forbidden("STUDIO_PRO_REQUIRED")
    return current_user


async def require_pro(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """생성·편집·AI 생성·발행 계열: 유효한(미만료) Pro 구독·pro_creator만 통과."""
    user = _load_user(current_user.uid)
    if not _is_pro_plan(user):
        raise _forbidden("STUDIO_PRO_REQUIRED")
    if not _is_active(_subscription(user)):
        raise _forbidden("STUDIO_SUBSCRIPTION_EXPIRED")
    return current_user

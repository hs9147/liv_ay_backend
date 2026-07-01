"""
Idempotency 캐시 — 클라이언트가 Idempotency-Key 헤더로 동일 요청을 재전송할 때
(앱 백그라운드 전환 중 타임아웃 등으로 인한 네트워크 오류 재시도) 같은 응답을
그대로 재반환해 AI 재호출·크레딧 이중 차감을 방지한다.
Cloud Run은 다중 인스턴스로 배포되므로 재시도가 다른 인스턴스에 갈 수 있어
Firestore를 공유 저장소로 사용한다.
"""
import logging
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

_COLLECTION = "idempotency_cache"
_TTL_SECONDS = 120


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_cached_response(db, key: str) -> dict | None:
    """캐시된 응답이 있으면 {"status_code": int, "body": Any} 반환, 없거나 만료됐으면 None."""
    if not key:
        return None
    try:
        doc = db.collection(_COLLECTION).document(key).get()
        if not doc.exists:
            return None
        data = doc.to_dict() or {}
        expires_at = data.get("expires_at")
        if expires_at is not None and expires_at < _now():
            return None
        return {"status_code": data.get("status_code", 200), "body": data.get("body")}
    except Exception as e:
        logger.warning(f"Idempotency cache read failed: {e}")
        return None


def save_cached_response(db, key: str, status_code: int, body) -> None:
    if not key:
        return
    try:
        db.collection(_COLLECTION).document(key).set({
            "status_code": status_code,
            "body": body,
            "created_at": _now(),
            "expires_at": _now() + timedelta(seconds=_TTL_SECONDS),
        })
    except Exception as e:
        logger.warning(f"Idempotency cache write failed: {e}")

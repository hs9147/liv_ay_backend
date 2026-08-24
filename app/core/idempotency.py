"""
Idempotency 캐시 — 클라이언트가 Idempotency-Key 헤더로 동일 요청을 재전송할 때
(앱 백그라운드 전환 중 타임아웃 등으로 인한 네트워크 오류 재시도) 같은 응답을
그대로 재반환해 AI 재호출·크레딧 이중 차감을 방지한다.
Cloud Run은 다중 인스턴스로 배포되므로 재시도가 다른 인스턴스에 갈 수 있어
Firestore를 공유 저장소로 사용한다.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import Response

from app.core.firebase import get_db

logger = logging.getLogger(__name__)

_COLLECTION = "idempotency_cache"
_TTL_SECONDS = 120


def _validate_response_schema(body: Any, endpoint: str) -> bool:
    """응답 스키마 검증: 필수 필드가 있는지 확인"""
    if not isinstance(body, dict):
        return True  # non-dict 응답은 그대로 통과

    # 엔드포인트별 필수 필드 정의
    required_fields_map = {
        '/game/start': ['session_id'],
        '/game/next': ['scene', 'turn_count'],
        '/multi/room': ['instance_id'],
        '/multi': ['waiting', 'queued'],  # submitMultiAction 등
        '/image/generate': ['image_url'],
        '/audio/bgm/generate': ['audio_url'],
    }

    # 엔드포인트 매칭
    for path_prefix, required_fields in required_fields_map.items():
        if path_prefix in endpoint:
            # 필수 필드 중 하나라도 있으면 OK
            if any(field in body for field in required_fields):
                return True
            # 에러 응답은 정상 (blocked, error 등)
            if 'blocked' in body or 'error' in body or 'detail' in body:
                return True
            logger.warning(
                f"Response validation failed for {endpoint}: "
                f"missing required fields {required_fields}, got keys: {list(body.keys())}"
            )
            return False

    # 매핑에 없는 엔드포인트는 통과
    return True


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


def save_cached_response(db, key: str, status_code: int, body, endpoint: str = "") -> None:
    """응답을 캐시에 저장. 응답 스키마 검증 후 저장."""
    if not key:
        return

    # 응답 검증 (실패 시에도 저장은 하지만 경고 로그)
    if not _validate_response_schema(body, endpoint):
        logger.warning(
            f"⚠️ Saving potentially incomplete response for key={key}, endpoint={endpoint}"
        )

    try:
        db.collection(_COLLECTION).document(key).set({
            "status_code": status_code,
            "body": body,
            "created_at": _now(),
            "expires_at": _now() + timedelta(seconds=_TTL_SECONDS),
            "endpoint": endpoint,  # 디버깅용
        })
    except Exception as e:
        logger.warning(f"Idempotency cache write failed: {e}")


def install_idempotency(app, is_idempotent: Callable[[str], bool]) -> None:
    """Idempotency-Key 미들웨어를 앱에 붙인다.

    **배포 단위마다 대상 경로가 다르다.** 생성 엔드포인트가 media-api로 옮겨 갔으므로
    이 보호도 함께 가야 한다 — 안 따라가면 재시도 한 번에 보석이 두 번 빠지고,
    사용자는 그림 하나 값으로 두 번 낸다. 그래서 구현은 하나만 두고 **경로만 각자**
    넘긴다(라우터와 같은 원칙 — 복사하지 않는다).
    """
    @app.middleware("http")
    async def idempotency_middleware(request: Request, call_next):
        key = request.headers.get("Idempotency-Key")
        if not key or request.method != "POST" or not is_idempotent(request.url.path):
            return await call_next(request)

        db = get_db()
        cached = get_cached_response(db, key)
        if cached is not None:
            return Response(
                content=json.dumps(cached["body"]),
                status_code=cached["status_code"],
                media_type="application/json",
            )

        response = await call_next(request)
        if response.status_code < 400:
            body = b""
            async for chunk in response.body_iterator:
                body += chunk
            try:
                save_cached_response(
                    db, key, response.status_code, json.loads(body),
                    endpoint=request.url.path,
                )
            except Exception:
                pass
            return Response(
                content=body,
                status_code=response.status_code,
                headers=dict(response.headers),
                media_type=response.media_type,
            )
        return response

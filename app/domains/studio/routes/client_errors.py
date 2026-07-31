"""스튜디오 웹 오류 수집 (관측).

브라우저에서 터진 오류는 서버 로그에 흔적이 없다 — 사용자만 알고 우리는 모른다.
이 라우트는 그것을 구조화 로그(severity=ERROR)로 올려 Error Reporting이 묶게 한다.
게이트는 읽기 등급(A-1): Pro 만료 사용자도 오류는 보고할 수 있어야 한다.
"""
import logging

from fastapi import APIRouter, Depends

from app.core.dependencies import AuthenticatedUser
from app.domains.studio.deps import require_studio_read
from app.models.studio import StudioClientErrorRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/studio", tags=["studio-observability"])


@router.post("/client-errors", status_code=202)
async def report_client_error(
    payload: StudioClientErrorRequest,
    user: AuthenticatedUser = Depends(require_studio_read),
):
    logger.error(
        f"studio client error: {payload.message}",
        extra={
            "clientError": {
                "message": payload.message,
                "code": payload.code,
                "path": payload.path,
                "stack": payload.stack,
            },
            "uid": user.uid,
            "clientRequestId": payload.request_id,
        },
    )
    return {"accepted": True}

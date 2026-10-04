from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.vn_preview_service import StudioVnPreviewService
from app.shared.vn_preview import start_preview, next_preview, delete_preview

router = APIRouter(prefix="/studio/vn-preview", tags=["studio-vn-preview"])


class PreviewChoice(BaseModel):
    choice_id: int | None = None
    custom_text: str | None = Field(default=None, min_length=1, max_length=200)


def _error(e):
    code = getattr(e, "code", "")
    status = 403 if isinstance(e, PermissionError) else 400
    if code == "STUDIO_PREVIEW_NOT_FOUND": status = 404
    if code == "STUDIO_PREVIEW_EXPIRED": status = 410
    if code == "STUDIO_PREVIEW_UNAVAILABLE": status = 503
    if code in {"INSUFFICIENT_COIN_BALANCE", "INSUFFICIENT_GEM_BALANCE"}: status = 402
    return HTTPException(status_code=status, detail=error_detail(e))


@router.post("/works/{work_id}/start", status_code=201)
async def start(work_id: str, user: AuthenticatedUser = Depends(require_pro)):
    try:
        db = get_db()
        payload = StudioVnPreviewService(db).payload(user.uid, work_id)
        return await start_preview(db, user.uid, work_id, payload)
    except (ValueError, PermissionError) as e:
        raise _error(e)


@router.post("/sessions/{session_id}/next")
async def next_scene(session_id: str, req: PreviewChoice, user: AuthenticatedUser = Depends(require_pro)):
    try:
        return await next_preview(get_db(), user.uid, session_id, req.choice_id, req.custom_text)
    except (ValueError, PermissionError) as e:
        raise _error(e)


@router.delete("/sessions/{session_id}")
async def close(session_id: str, user: AuthenticatedUser = Depends(require_studio_read)):
    try:
        delete_preview(get_db(), user.uid, session_id)
        return {"session_id": session_id}
    except (ValueError, PermissionError) as e:
        raise _error(e)

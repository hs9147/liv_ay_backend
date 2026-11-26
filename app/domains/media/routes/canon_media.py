"""/api/v1/canon/media — 장면에 처음 나온 원작 인물의 초상화·목소리(한 번만 만든다)."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import AppError, AppPermissionError, error_detail
from app.models.image import ImageStyle

router = APIRouter(prefix="/canon", tags=["canon-media"])


class MediaRequest(BaseModel):
    content_id: str
    character_id: str


def get_service():
    from app.core.firebase import get_db
    from app.domains.media.services.canon_media_service import build_service
    return build_service(get_db())


@router.post("/media")
async def ensure_media(req: MediaRequest, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await get_service().ensure(user.uid, req.content_id, req.character_id)
    except AppError as e:
        status = 404 if e.code == "CHARACTER_NOT_FOUND" else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


class RedrawRequest(BaseModel):
    content_id: str
    character_id: str
    style: ImageStyle = ImageStyle.ANIME


@router.post("/media/redraw")
async def redraw(req: RedrawRequest, user: AuthenticatedUser = Depends(get_current_user)):
    """작가가 인물 초상화를 원하는 화풍으로 다시 그린다(1💎)."""
    try:
        return await get_service().redraw(user.uid, req.content_id, req.character_id, req.style.value)
    except AppPermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except AppError as e:
        status = 404 if e.code == "CHARACTER_NOT_FOUND" else (
            402 if e.code in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400)
        raise HTTPException(status_code=status, detail=error_detail(e))


@router.get("/media/{content_id}/portraits")
async def portraits(content_id: str, ids: str = "", user: AuthenticatedUser = Depends(get_current_user)):
    """창작 화면의 인물 목록에 붙일 초상화. ids는 쉼표로 구분(최대 200)."""
    try:
        cids = [i for i in ids.split(",") if i][:200]
        return {"portraits": get_service().portraits(user.uid, content_id, cids)}
    except AppPermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))

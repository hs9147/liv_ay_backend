"""/api/v1/canon/media — 장면에 처음 나온 원작 인물의 초상화·목소리(한 번만 만든다)."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import AppError, error_detail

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

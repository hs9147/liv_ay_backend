"""/api/v1/canon — 원문 올리기, 짓기 상태, 인물 카드 다듬기, 시작 시점."""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import AppError, AppPermissionError, error_detail
from app.domains.canon.service import MAX_SOURCE_CHARS, CanonContents, start_background_build

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/canon", tags=["canon"])

_NOT_FOUND = {"CONTENT_NOT_FOUND", "CHARACTER_NOT_FOUND"}


class CreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    synopsis: str = Field(default="", max_length=1000)
    is_adult: bool = False
    text: str = Field(min_length=1, max_length=MAX_SOURCE_CHARS)


class CardUpdate(BaseModel):
    description: Optional[str] = Field(default=None, max_length=500)
    faction: Optional[str] = Field(default=None, max_length=50)


class SettingsUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=100)
    synopsis: Optional[str] = Field(default=None, max_length=1000)
    is_adult: Optional[bool] = None
    start_chapter: Optional[int] = Field(default=None, ge=1)


def get_contents() -> CanonContents:
    from app.core.firebase import get_db
    from app.domains.canon.store import get_canon_store
    store = get_canon_store()
    if store is None:
        raise AppError("CANON_STORE_UNAVAILABLE")
    return CanonContents(get_db(), store)


async def moderate(uid: str, text: str, is_adult: bool) -> None:
    """제목·소개 동기 판정(짧다). 원문은 길어서 여기서 보지 않는다."""
    from app.core.firebase import get_db
    from app.shared.moderation_service import check_text
    r = await check_text(get_db(), uid, "content_meta", text, is_adult=is_adult)
    if not (r.allowed or r.error):
        raise AppError("INPUT_BLOCKED")


def assert_app_editable(content_id: str) -> None:
    """A-4 단일 원본: Studio가 맡은 콘텐츠는 앱에서 고치지 못한다(고치는 곳은 Studio 하나)."""
    from app.core.firebase import get_db
    doc = get_db().collection("contents_public").document(content_id).get()
    if doc.exists and (doc.to_dict() or {}).get("managed_by_studio"):
        raise AppPermissionError("STUDIO_MANAGED_CONTENT")


def _http(e: Exception) -> HTTPException:
    if isinstance(e, AppPermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    return HTTPException(status_code=404 if getattr(e, "code", "") in _NOT_FOUND else 400, detail=error_detail(e))


@router.post("/contents", status_code=201)
async def create(req: CreateRequest, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        await moderate(user.uid, f"{req.title}\n{req.synopsis}", req.is_adult)
        svc = get_contents()
        nickname = ((svc.db.collection("users").document(user.uid).get().to_dict()) or {}).get("nickname", "")
        content_id = svc.create(user.uid, nickname, req.title, req.synopsis, req.is_adult, req.text)
        start_background_build(svc, content_id, req.text)
        return {"content_id": content_id, "status": "building"}
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.post("/contents/{content_id}/build", status_code=202)
async def rebuild(content_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        assert_app_editable(content_id)
        svc = get_contents()
        start_background_build(svc, content_id, svc.prepare_rebuild(user.uid, content_id))
        return {"content_id": content_id, "status": "building"}
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.get("/contents/{content_id}")
async def status(content_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return get_contents().status(user.uid, content_id)
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.get("/contents/{content_id}/characters")
async def characters(content_id: str, q: str = "", offset: int = 0, limit: int = 50,
                     user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await get_contents().characters(user.uid, content_id, q, max(0, offset), min(max(1, limit), 200))
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.patch("/contents/{content_id}/characters/{character_id}")
async def update_card(content_id: str, character_id: str, body: CardUpdate,
                      user: AuthenticatedUser = Depends(get_current_user)):
    try:
        assert_app_editable(content_id)
        fields = body.model_dump(exclude_none=True)
        if fields:
            await moderate(user.uid, "\n".join(fields.values()), False)
        await get_contents().update_card(user.uid, content_id, character_id, fields)
        return {"updated": character_id}
    except (AppError, AppPermissionError) as e:
        raise _http(e)


@router.patch("/contents/{content_id}/settings")
async def update_settings(content_id: str, body: SettingsUpdate, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        assert_app_editable(content_id)
        if body.title is not None or body.synopsis is not None:
            await moderate(user.uid, f"{body.title or ''}\n{body.synopsis or ''}", bool(body.is_adult))
        get_contents().update_settings(user.uid, content_id, **body.model_dump(exclude_none=True))
        return {"updated": content_id}
    except (AppError, AppPermissionError) as e:
        raise _http(e)

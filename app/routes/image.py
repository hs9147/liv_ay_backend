from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from typing import Optional

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.image import (
    ImageGenerateRequest, ImageGenerateResponse,
    ImageStyle, ImageTarget, get_style_list, MAX_CHAR_REFS,
)
from app.services.image_gen_service import ImageGenService
from app.services.prompt_gen_service import PromptGenService

router = APIRouter(prefix="/image", tags=["image"])


def get_image_service() -> ImageGenService:
    return ImageGenService(get_db())


# ── 화풍 목록 ─────────────────────────────────────────────

@router.get("/styles")
async def get_styles():
    """지원 화풍 목록"""
    return {"styles": [s.model_dump() for s in get_style_list()]}


# ── 프롬프트 자동생성 ─────────────────────────────────────

class CharacterPromptRequest(BaseModel):
    content_id: str
    character_id: str
    style: ImageStyle = ImageStyle.ANIME
    user_prompt: str = Field(default="", max_length=300)


class CoverPromptRequest(BaseModel):
    content_id: str
    character_ids: list[str] = Field(default_factory=list)
    style: ImageStyle = ImageStyle.ANIME
    user_prompt: str = Field(default="", max_length=300)


class PromptResponse(BaseModel):
    positive: str
    negative: str


@router.post("/prompt/character", response_model=PromptResponse)
async def generate_character_prompt(
    body: CharacterPromptRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """캐릭터 이미지 SD 프롬프트 AI 자동생성"""
    db = get_db()
    priv_doc = db.collection("contents_private").document(body.content_id).get()
    if not priv_doc.exists:
        raise HTTPException(status_code=404, detail="Content not found")
    characters = (priv_doc.to_dict() or {}).get("characters", [])
    char = next((c for c in characters if c.get("character_id") == body.character_id), None)
    if not char:
        raise HTTPException(status_code=404, detail="Character not found")

    svc = PromptGenService()
    positive, negative = await svc.character_prompt(
        char.get("static", {}), body.style, user_prompt=body.user_prompt
    )
    return PromptResponse(positive=positive, negative=negative)


@router.post("/prompt/cover", response_model=PromptResponse)
async def generate_cover_prompt(
    body: CoverPromptRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """표지 이미지 SD 프롬프트 AI 자동생성"""
    db = get_db()
    priv_doc = db.collection("contents_private").document(body.content_id).get()
    if not priv_doc.exists:
        raise HTTPException(status_code=404, detail="Content not found")
    priv_data = priv_doc.to_dict() or {}

    pub_doc = db.collection("contents_public").document(body.content_id).get()
    pub_data = pub_doc.to_dict() if pub_doc.exists else {}
    title = pub_data.get("title", "")
    synopsis = priv_data.get("synopsis", "") or pub_data.get("synopsis", "")

    char_map = {c.get("character_id"): c for c in priv_data.get("characters", [])}
    selected = [char_map[cid] for cid in body.character_ids[:MAX_CHAR_REFS] if cid in char_map]
    chars_static = [c.get("static", {}) for c in selected]

    svc = PromptGenService()
    positive, negative = await svc.cover_prompt(
        title, synopsis, chars_static, body.style, user_prompt=body.user_prompt
    )
    return PromptResponse(positive=positive, negative=negative)


# ── 이미지 생성 ───────────────────────────────────────────

@router.post("/generate/character", response_model=ImageGenerateResponse)
async def generate_character(
    body: ImageGenerateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    캐릭터 이미지 생성 (1보석)
    - prompt_override 필수 (프론트에서 전달)
    - 실패 시 자동 환불
    """
    if body.target == ImageTarget.CHARACTER and not body.character_id:
        raise HTTPException(status_code=400, detail="character_id is required")

    svc = get_image_service()
    try:
        result = await svc._generate_character(
            uid=current_user.uid,
            content_id=body.content_id,
            target=body.target,
            style=body.style,
            character_id=body.character_id,
            prompt_override=body.prompt_override,
        )
        return result
    except ValueError as e:
        status = 402 if "Insufficient" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e))

from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.image import (
    ImageGenerateRequest, ImageGenerateResponse,
    ImageTarget, get_style_list,
)
from app.services.image_gen_service import ImageGenService

router = APIRouter(prefix="/image", tags=["image"])


def get_image_service() -> ImageGenService:
    return ImageGenService(get_db())


@router.get("/styles")
async def get_styles():
    """지원 화풍 목록"""
    return {"styles": [s.model_dump() for s in get_style_list()]}


@router.post("/generate/character", response_model=ImageGenerateResponse)
async def generate_character(
    body: ImageGenerateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    AI 이미지 생성
    - 1보석 차감 (실패 시 100% 자동 환불)
    - 캐릭터: 배경 투명, 세로형 (832×1216)
    - 결과: WebP URL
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

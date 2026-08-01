from fastapi import APIRouter, Depends, HTTPException

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.models.image import (
    ImageGenerateRequest, ImageGenerateResponse,
    get_style_list,
)
from app.domains.media.services.image_gen_service import ImageGenService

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
    캐릭터 이미지 생성
    - 1보석 차감 (실패 시 100% 자동 환불)
    - 배경 투명, 세로형 (832×1216), WebP 반환
    """
    svc = get_image_service()
    try:
        result = await svc.generate_character(
            uid=current_user.uid,
            content_id=body.content_id,
            style=body.style,
            character_id=body.character_id,
        )
        _record_image_tutorial(current_user.uid)
        return result
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))


def _record_image_tutorial(uid: str) -> None:
    from app.shared.credit_engine import CreditEngine
    CreditEngine(get_db()).record_tutorial_step(uid, "first_image_gen")


@router.post("/generate/character/closeup", response_model=ImageGenerateResponse)
async def generate_character_closeup(
    body: ImageGenerateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    캐릭터 클로즈업(버스트샷) 이미지 생성
    - 전신 이미지를 img2img 참조로 사용 (전신 이미지가 있어야 생성 가능)
    - 스타일 입력 없이 원본 이미지 스타일 유지에 집중
    - 1보석 차감 (실패 시 100% 자동 환불)
    """
    svc = get_image_service()
    try:
        result = await svc.generate_character_closeup(
            uid=current_user.uid,
            content_id=body.content_id,
            character_id=body.character_id,
        )
        _record_image_tutorial(current_user.uid)
        return result
    except ValueError as e:
        status = 402 if getattr(e, "code", None) in ("INSUFFICIENT_GEM_BALANCE", "INSUFFICIENT_COIN_BALANCE") else 400
        raise HTTPException(status_code=status, detail=error_detail(e))

from fastapi import APIRouter

from app.models.image import get_style_list

router = APIRouter(prefix="/image", tags=["image"])


@router.get("/styles")
async def get_styles():
    """지원 화풍 목록"""
    return {"styles": [s.model_dump() for s in get_style_list()]}


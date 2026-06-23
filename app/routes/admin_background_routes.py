"""
관리자 배경 이미지 풀 관리 라우트.

엔드포인트:
  - POST /admin/background/generate-pending: 대기 중인 이미지 생성
  - GET /admin/background/pending: 대기 중인 항목 조회
  - POST /admin/background/mark-needed: 특정 조합 생성 대기로 표시
"""
import logging
from fastapi import APIRouter, Depends, HTTPException
from google.cloud.firestore import Client

from app.core.firebase import get_firestore_client
from app.services.background_image_pool_service import BackgroundImagePoolService
from app.services.background_task_service import BackgroundTaskService
from app.models.image import ImageStyle

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/background", tags=["admin-background"])


def _is_admin(db: Client, uid: str) -> bool:
    """관리자 권한 확인 (예시 - 실제 구현에서 수정 필요)."""
    try:
        doc = db.collection("users").document(uid).get()
        user = doc.to_dict() or {}
        return user.get("is_admin", False)
    except:
        return False


@router.get("/pending")
async def get_pending_generations(
    uid: str = None,
    db: Client = Depends(get_firestore_client),
):
    """대기 중인 배경 이미지 생성 목록 조회.

    쿼리 파라미터:
      - uid: 요청자 (관리자 권한 확인용)
    """
    if not uid or not _is_admin(db, uid):
        raise HTTPException(status_code=403, detail="Admin access required")

    pool = BackgroundImagePoolService(db)
    pending = pool.get_pending_generations(limit=50)

    return {
        "total": len(pending),
        "items": pending,
    }


@router.post("/mark-needed")
async def mark_image_as_needed(
    body: dict,
    db: Client = Depends(get_firestore_client),
):
    """특정 (era, location, style) 조합을 생성 대기로 표시.

    요청 본문:
      {
        "uid": "user_id",
        "era": "시대",
        "location": "장소",
        "style": "game_scene"
      }
    """
    uid = body.get("uid")
    if not uid or not _is_admin(db, uid):
        raise HTTPException(status_code=403, detail="Admin access required")

    era = body.get("era", "")
    location = body.get("location", "")
    style_str = body.get("style", "game_scene")

    try:
        style = ImageStyle(style_str)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid style: {style_str}")

    pool = BackgroundImagePoolService(db)
    success = pool.mark_needed(era, location, style)

    if not success:
        raise HTTPException(status_code=500, detail="Failed to mark as needed")

    return {
        "success": True,
        "era": era,
        "location": location,
        "style": style_str,
    }


@router.post("/generate-pending")
async def generate_pending_images(
    body: dict,
    db: Client = Depends(get_firestore_client),
):
    """대기 중인 배경 이미지 생성 실행.

    요청 본문:
      {
        "uid": "user_id",
        "limit": 10  (최대 생성 수)
      }
    """
    uid = body.get("uid")
    if not uid or not _is_admin(db, uid):
        raise HTTPException(status_code=403, detail="Admin access required")

    limit = min(body.get("limit", 10), 50)  # 최대 50개

    task_service = BackgroundTaskService(db)
    result = await task_service.process_pending_generations(limit=limit)

    return result

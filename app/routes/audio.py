from fastapi import APIRouter, Depends, Query
from app.core.firebase import get_db
from app.core.auth import get_current_user, AuthenticatedUser

router = APIRouter(prefix="/audio", tags=["audio"])


@router.get("/catalog")
async def get_audio_catalog(
    category: str = Query(default="all"),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    오디오 카탈로그 반환.
    - 플랫폼 기본 트랙 + 사용자가 구매한 아이템의 트랙 포함
    - category: bgm | sfx | all
    """
    db = get_db()

    # 플랫폼 기본 카탈로그
    catalog_ref = db.collection("audio_catalog")
    if category != "all":
        catalog_ref = catalog_ref.where("category", "==", category)
    items = [doc.to_dict() for doc in catalog_ref.stream()]

    # 사용자 보유 카탈로그 아이템 ID 조회
    owned_refs = db.collection("users").document(current_user.uid)\
                   .collection("owned_catalog_items").stream()
    owned_ids = {doc.id for doc in owned_refs}

    for item in items:
        item["owned"] = item.get("item_id") in owned_ids

    return {"items": items}

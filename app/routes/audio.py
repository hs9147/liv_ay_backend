from fastapi import APIRouter, Depends, Query
from app.core.firebase import get_db
from app.core.dependencies import get_current_user, AuthenticatedUser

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

    # 카탈로그 아이템 → 상점 아이템 역매핑 (구매 팝업용)
    shop_docs = db.collection("shop_items").where("is_available", "==", True).stream()
    catalog_to_shop: dict[str, str] = {}
    for sdoc in shop_docs:
        sdata = sdoc.to_dict() or {}
        for cid in sdata.get("catalog_items", []):
            catalog_to_shop[cid] = sdata.get("item_id", sdoc.id)

    for item in items:
        item_id = item.get("item_id") or item.get("catalog_item_id", "")
        item["owned"] = item_id in owned_ids
        item["shop_item_id"] = catalog_to_shop.get(item_id)

    return {"items": items}

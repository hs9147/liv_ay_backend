from fastapi import APIRouter, Depends, HTTPException, Query
from app.core.firebase import get_db
from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.models.shop import ShopPurchaseRequest
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine
from datetime import datetime, timezone
from google.cloud import firestore as fs
from google.cloud.firestore_v1.base_query import FieldFilter

router = APIRouter(prefix="/shop", tags=["shop"])


@router.get("/items")
async def get_shop_items(
    category: str = Query(default="all"),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """상점 아이템 목록 반환 (카테고리 필터)"""
    db = get_db()
    ref = db.collection("shop_items").where(filter=FieldFilter("is_available", "==", True))
    if category != "all":
        ref = ref.where(filter=FieldFilter("category", "==", category))

    items = [doc.to_dict() for doc in ref.stream()]

    owned_refs = db.collection("users").document(current_user.uid)\
                   .collection("owned_items").stream()
    owned_ids = {doc.id for doc in owned_refs}

    for item in items:
        item["owned"] = item.get("item_id") in owned_ids

    return {"items": items}


@router.get("/items/{item_id}")
async def get_shop_item(
    item_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """상점 아이템 상세 조회"""
    db = get_db()
    item_doc = db.collection("shop_items").document(item_id).get()
    if not item_doc.exists:
        raise HTTPException(status_code=404, detail={"code": "ITEM_NOT_FOUND", "params": {}})
    item = item_doc.to_dict() or {}

    owned_ref = db.collection("users").document(current_user.uid)\
                  .collection("owned_items").document(item_id)
    item["owned"] = owned_ref.get().exists

    return item


@router.post("/purchase")
async def purchase_shop_item(
    body: ShopPurchaseRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """상점 아이템 구매 (보석 차감)"""
    db = get_db()

    item_doc = db.collection("shop_items").document(body.item_id).get()
    if not item_doc.exists:
        raise HTTPException(status_code=404, detail={"code": "ITEM_NOT_FOUND", "params": {}})
    item = item_doc.to_dict() or {}
    if not item.get("is_available", True):
        raise HTTPException(status_code=400, detail={"code": "ITEM_NOT_FOR_SALE", "params": {}})

    owned_ref = db.collection("users").document(current_user.uid)\
                  .collection("owned_items").document(body.item_id)

    now = datetime.now(timezone.utc)

    # 중복 구매 방지: 트랜잭션으로 소유 여부 확인 + 소유권 등록을 원자적으로 처리
    transaction = db.transaction()

    @fs.transactional
    def _claim_item(txn):
        snap = owned_ref.get(transaction=txn)
        if snap.exists:
            return False
        txn.set(owned_ref, {"item_id": body.item_id, "purchased_at": now})
        return True

    if not _claim_item(transaction):
        raise HTTPException(status_code=409, detail={"code": "ITEM_ALREADY_OWNED", "params": {}})

    gem_cost = item.get("gem_cost", 0)
    credit = CreditEngine(db)
    try:
        tx = credit.apply_gem(
            uid=current_user.uid,
            amount=-gem_cost,
            rate=0,
            tx_type=TransactionType.ITEM_PURCHASE,
        )
    except ValueError as e:
        owned_ref.delete()  # 보석 부족 시 소유권 롤백
        raise HTTPException(status_code=402, detail=error_detail(e))

    catalog_base = db.collection("users").document(current_user.uid)\
                     .collection("owned_catalog_items")
    for cid in item.get("catalog_items", []):
        catalog_base.document(cid).set({"catalog_item_id": cid, "purchased_at": now})

    return {
        "item_id": body.item_id,
        "gem_spent": gem_cost,
        "gem_balance": tx["balance_after"],
        "message": f"'{item.get('name', '')}' 아이템을 구매했습니다.",
    }

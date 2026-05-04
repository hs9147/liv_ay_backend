from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.firebase import get_db
from app.models.settlement import CashoutRequest, PurchaseRequest
from app.services.settlement_service import SettlementService
from app.services.purchase_service import PurchaseService

router = APIRouter(prefix="/credit", tags=["credit"])


def get_settlement_service() -> SettlementService:
    return SettlementService(get_db())

def get_purchase_service() -> PurchaseService:
    return PurchaseService(get_db())


# ── 상품 목록 ──────────────────────────────────────────────

@router.get("/products")
async def get_products():
    """인앱 결제 상품 목록 (인증 불필요)"""
    svc = get_purchase_service()
    return {"products": svc.get_products()}


# ── 결제 처리 ──────────────────────────────────────────────

@router.post("/purchase")
async def purchase(
    body: PurchaseRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    인앱 결제 완료 후 영수증 검증 및 크레딧 지급
    - 보석 지급
    - 광고 끄기 시간 설정 (결제 시각 기준, 중첩 불가)
    - 프로 구독 처리
    """
    svc = get_purchase_service()
    try:
        return await svc.process_purchase(
            uid=current_user.uid,
            product_id=body.product_id,
            store=body.store,
            store_receipt=body.store_receipt,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── 거래 내역 ──────────────────────────────────────────────

@router.get("/transactions")
async def get_transactions(
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=50),
    currency: Optional[str] = Query(default=None, description="coin | gem"),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """거래 내역 조회"""
    svc = get_settlement_service()
    return svc.get_transactions(current_user.uid, page, size, currency)


# ── 크리에이터 수익 ────────────────────────────────────────

@router.get("/revenue")
async def get_revenue(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    크리에이터 수익 요약 (프로 등급만)
    - 현금화 가능 코인
    - 정산 제외 내역
    - 현재 순위/수익률
    """
    svc = get_settlement_service()
    try:
        return svc.get_revenue_summary(current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── 현금화 신청 ────────────────────────────────────────────

@router.post("/cashout")
async def request_cashout(
    body: CashoutRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    현금화 신청 (프로 크리에이터만)
    - 최소 10,000코인
    - 원천징수 3.3% 자동 계산
    - 계좌 검증 후 영업일 기준 3~5일 내 지급
    """
    svc = get_settlement_service()
    try:
        return svc.request_cashout(current_user.uid, body)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

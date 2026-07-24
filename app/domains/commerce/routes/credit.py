import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional

from app.core.dependencies import get_current_user, AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.models.settlement import (
    CashoutRequest,
    CashRateResponse,
    PayoutAccountRequest,
    PurchaseRequest,
    CashPurchaseRequest,
    CASH_PURCHASE_PRODUCTS,
    TossPrepareRequest,
    TossPrepareResponse,
    TossConfirmRequest,
    TossConfirmResponse,
    GemRefundRequest,
    GemRefundResponse,
    SubscriptionCancelRequest,
    SubscriptionCancelResponse,
)
from app.models.transaction import TransactionType
from app.shared.credit_engine import CreditEngine
from app.domains.commerce.services.settlement_service import SettlementService
from app.domains.commerce.services.purchase_service import PurchaseService
from app.domains.commerce.services.toss_payment_service import TossPaymentService
from app.domains.commerce.services.refund_service import RefundService, SubscriptionService

router = APIRouter(prefix="/credit", tags=["credit"])


def get_settlement_service() -> SettlementService:
    return SettlementService(get_db())

def get_purchase_service() -> PurchaseService:
    return PurchaseService(get_db())

def get_toss_payment_service() -> TossPaymentService:
    return TossPaymentService(get_db())

def get_refund_service() -> RefundService:
    return RefundService(get_db())

def get_subscription_service() -> SubscriptionService:
    return SubscriptionService(get_db())


# ── 상품 목록 ──────────────────────────────────────────────

@router.get("/products")
async def get_products():
    """인앱 결제 상품 목록 (인증 불필요)"""
    svc = get_purchase_service()
    return {"products": svc.get_products()}


# ── 결제 처리 (IAP) ──────────────────────────────────────────────

@router.post("/purchase")
async def purchase(
    body: PurchaseRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    인앱 결제 완료 후 영수증 검증 상 크레딧 지급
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
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── 결제 처리 (토스페이먼츠 웹) ──────────────────────────────────────────────

@router.post("/toss-prepare", response_model=TossPrepareResponse)
async def toss_prepare(body: TossPrepareRequest):
    """
    토스페이먼츠 결제 준비 (비회원 접근 가능 - 토스 승인 심사용)
    - 주문 ID 생성
    - 금액 검증
    - 프론트엔드에 결제 정보 반환
    - 비회원의 경우 임시 UID 생성 (실제 젬 지급은 confirm 시 로그인 필요)
    """
    svc = get_toss_payment_service()
    try:
        # 비회원 접근 허용 (임시 UID는 'guest_' 접두)
        uid = "guest_" + str(uuid.uuid4())
        return await svc.prepare_payment(
            uid=uid,
            product_id=body.product_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/toss-confirm", response_model=TossConfirmResponse)
async def toss_confirm(
    body: TossConfirmRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    토스페이먼츠 결제 승인
    - 토스 API 호출하여 결제 검증
    - 중복 결제 방지
    - 보석 지급
    """
    svc = get_toss_payment_service()
    try:
        return await svc.confirm_payment(
            uid=current_user.uid,
            order_id=body.order_id,
            payment_key=body.payment_key,
            amount=body.amount,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── 환불 ──────────────────────────────────────────────────

@router.post("/refund-gem", response_model=GemRefundResponse)
async def refund_gem(
    body: GemRefundRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    젬 구매 환불
    - 7일 이내 구매
    - 구매한 젬을 1개도 사용하지 않은 경우에만 환불 가능
    """
    svc = get_refund_service()
    try:
        return await svc.refund_gem_purchase(
            uid=current_user.uid,
            order_id=body.order_id,
            reason=body.reason,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


@router.post("/subscription/cancel", response_model=SubscriptionCancelResponse)
async def cancel_subscription(
    body: SubscriptionCancelRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Pro 구독 해지
    - 지급한 재화 종류가 다양하여 미사용분 금액 환산 어려움
    - 익월부터 자동 갱신 중단 (당월 혜택은 유지)
    """
    svc = get_subscription_service()
    try:
        return await svc.cancel_subscription(
            uid=current_user.uid,
            subscription_id=body.subscription_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── PRO 캐시 상점 ──────────────────────────────────────────

@router.post("/cash-purchase")
async def cash_purchase(
    body: CashPurchaseRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """PRO 크리에이터 전용: 수익 캐시로 보석/코인 구매"""
    db = get_db()

    user_doc = db.collection("users").document(current_user.uid).get()
    if not user_doc.exists:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "params": {}})
    user_data = user_doc.to_dict() or {}
    if user_data.get("creator_grade", {}).get("grade") != "pro_creator":
        raise HTTPException(status_code=403, detail={"code": "PRO_CREATOR_ONLY", "params": {}})

    product = CASH_PURCHASE_PRODUCTS[body.purchase_type]
    total_cash = product["cash_cost"] * body.quantity

    svc = SettlementService(db)
    summary = svc.get_revenue_summary(current_user.uid)
    if summary["cashable_cash"] < total_cash:
        raise HTTPException(
            status_code=402,
            detail={
                "code": "INSUFFICIENT_CASH",
                "params": {"balance": summary["cashable_cash"], "required": total_cash},
            },
        )

    now = datetime.now(timezone.utc)
    purchase_id = str(uuid.uuid4())
    db.collection("cashouts").document(purchase_id).set({
        "cashout_id": purchase_id,
        "uid": current_user.uid,
        "coin_amount": total_cash,
        "krw_amount": 0,
        "withholding_tax": 0,
        "net_amount": 0,
        "status": "paid",
        "purchase_type": "cash_purchase",
        "cash_purchase_type": body.purchase_type.value,
        "cash_purchase_quantity": body.quantity,
        "bank_code": "",
        "account_number": "",
        "account_holder": "",
        "created_at": now,
        "paid_at": now,
    })

    credit = CreditEngine(db)
    result: dict = {
        "cash_spent": total_cash,
        "remaining_cash": summary["cashable_cash"] - total_cash,
    }

    if product["gem"] > 0:
        gem_total = product["gem"] * body.quantity
        tx = credit.apply_gem(uid=current_user.uid, amount=gem_total, rate=0, tx_type=TransactionType.CASH_PURCHASE_GEM)
        result["gem_granted"] = gem_total
        result["gem_balance"] = tx["balance_after"]
        result["message"] = f"{total_cash}캐시로 보석 {gem_total}개를 구매했습니다."
    else:
        coin_total = product["coin"] * body.quantity
        tx = credit.apply_coin(uid=current_user.uid, amount=coin_total, tx_type=TransactionType.CASH_PURCHASE_COIN)
        result["coin_granted"] = coin_total
        result["coin_balance"] = tx["balance_after"]
        result["message"] = f"{total_cash}캐시로 코인 {coin_total}개를 구매했습니다."

    return result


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


# ── 크리에이터 수익 ──────────────────────────────────────────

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
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))


# ── 캐시 시세 ──────────────────────────────────────────────

@router.get("/cash-rate", response_model=CashRateResponse)
async def get_cash_rate(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    캐시 시세 및 예상 로열티 조회 (프로 크리에이터만)
    - 캐시 시세: (결제 수수료 제외 보석 판매액 - AI/서버 비용) / 판매 보석 수
    - 예상 로열티: 캐시 시세 × 크리에이터 수익률
    - 매일 자정 업데이트
    """
    svc = get_settlement_service()
    try:
        return svc.get_cash_rate(current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=error_detail(e))


@router.post("/settle-cash-rate", include_in_schema=False)
async def settle_cash_rate(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """매일 자정 캐시 시세 업데이트 (Cloud Scheduler / 운영자 전용)"""
    svc = get_settlement_service()
    return svc.compute_daily_cash_rate()


# ── 지급 계좌(통장) 등록 ─────────────────────────────────

@router.get("/payout-account")
async def get_payout_account(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """등록된 지급 계좌 조회 (계좌번호 마스킹). 미등록 시 registered=false."""
    svc = get_settlement_service()
    return svc.get_payout_account(current_user.uid)


@router.post("/payout-account")
async def register_payout_account(
    body: PayoutAccountRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """지급 계좌 등록/변경 (프로 크리에이터만). 현금화 시 이 계좌로 즉시 입금된다."""
    svc = get_settlement_service()
    try:
        return svc.register_payout_account(current_user.uid, body)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))


# ── 현금화 신청 ──────────────────────────────────────────

@router.post("/cashout")
async def request_cashout(
    body: CashoutRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    현금화 (프로 크리에이터만)
    - 최소 10,000캐시, 원천징수 3.3% 자동 계산
    - 사전 등록된 지급 계좌(payout-account) 필요
    - 일괄지급 없이 신청 즉시 입금 처리(status=paid)
    """
    svc = get_settlement_service()
    try:
        return svc.request_cashout(current_user.uid, body)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=error_detail(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_detail(e))

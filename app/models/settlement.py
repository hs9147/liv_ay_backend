from pydantic import BaseModel, Field
from typing import Literal, Optional
from datetime import datetime
from enum import Enum


class RevenueRate(int, Enum):
    """콘텐츠 점수 순위별 수익률"""
    BASE   = 30   # 기본 (전체)
    TOP100 = 50   # Top 100 (프로 크리에이터 3명 이상)
    TOP20  = 60   # Top 20 (프로 크리에이터 20명 이상)
    TOP3   = 70   # Top 3 (프로 크리에이터 100명 이상)


class SettlementStatus(str, Enum):
    PENDING   = "pending"    # 정산 대기
    CONFIRMED = "confirmed"  # 정산 확정
    PAID      = "paid"       # 지급 완료
    REJECTED  = "rejected"   # 거절 (미달 등)


class WithholdingRate(float, Enum):
    """원천징수율 - 향후 변동 가능"""
    DOMESTIC = 0.033   # 국내 3.3%
    FOREIGN  = 0.22    # 해외 22%


PLATFORM_FEE_RATE = 0.30   # 플랫폼 수수료 30%
PAYMENT_FEE_RATE  = 0.30   # 결제 수수료 (앱스토어/구글플레이)
GEM_TO_COIN_RATE  = 50     # 1보석 = 50코인
MIN_CASHOUT_CASH  = 10000  # 최소 환금 캐시 (= 10,000원)
CASHOUT_FEE_RATE  = 0.033  # 환금 수수료 3.3% (원천징수)


class RevenueRecord(BaseModel):
    """
    Firestore revenue/{uid}/records/{recordId}
    크리에이터 수익 개별 기록
    """
    record_id: str
    uid: str                          # 크리에이터 uid
    content_id: str
    consumer_uid: str                 # 소비자 uid

    coin_consumed: int                # 소비자가 소비한 코인
    revenue_rate: int                 # 수익률 (30/50/60/70)
    revenue_coin: int                 # 실제 수익 코인

    created_at: datetime


class SettlementSummary(BaseModel):
    """GET /credit/revenue 응답"""
    total_revenue_cash: int       # 누적 수익 캐시 (1캐시=1원)
    cashable_cash: int            # 현금화 가능 캐시
    pending_cash: int             # 정산 대기 캐시 (14일 미경과)
    revenue_rate: int             # 현재 수익률
    rank: Optional[int]           # 현재 콘텐츠 점수 순위
    next_rank_threshold: Optional[int]  # 다음 등급까지 필요 순위
    cashout_fee_info: str         # 환금 수수료 안내


class PayoutAccountRequest(BaseModel):
    """POST /credit/payout-account — 지급 계좌(통장) 등록/변경"""
    bank_code: str = Field(..., min_length=1)
    account_number: str = Field(..., min_length=8)
    account_holder: str = Field(..., min_length=1)
    resident_number_last: str = Field(..., min_length=7, max_length=7)  # 원천징수용


class CashoutRequest(BaseModel):
    """계좌 정보는 사전 등록된 지급 계좌(payout_account)를 사용한다."""
    cash_amount: int = Field(..., ge=MIN_CASHOUT_CASH)


class CashoutRecord(BaseModel):
    """Firestore cashouts/{cashoutId}"""
    cashout_id: str
    uid: str
    coin_amount: int
    krw_amount: int               # 원화 환산액
    withholding_tax: int          # 원천징수액
    net_amount: int               # 실수령액
    status: SettlementStatus
    bank_code: str
    account_number: str           # 마스킹 저장
    created_at: datetime
    paid_at: Optional[datetime] = None


class PurchaseRequest(BaseModel):
    product_id: str
    store: Literal["google_play", "app_store"]
    store_receipt: str            # 앱스토어 영수증 원문


class CashPurchaseType(str, Enum):
    GEM_SMALL  = "gem_small"   # 1000캐시 = 10보석
    GEM_LARGE  = "gem_large"   # 5000캐시 = 60보석
    GEM_MEGA   = "gem_mega"    # 20000캐시 = 300보석


CASH_PURCHASE_PRODUCTS: dict[CashPurchaseType, dict] = {
    CashPurchaseType.GEM_SMALL:  {"cash_cost": 1000,  "gem": 10,  "coin": 0},
    CashPurchaseType.GEM_LARGE:  {"cash_cost": 5000,  "gem": 60,  "coin": 0},
    CashPurchaseType.GEM_MEGA:   {"cash_cost": 20000, "gem": 300, "coin": 0},
}


class CashPurchaseRequest(BaseModel):
    purchase_type: CashPurchaseType
    quantity: int = Field(default=1, ge=1, le=100)


# ── 상품 정의 (코드와 분리) ─────────────────────────────
PRODUCTS = [
    {
        "product_id": "gem_10_1100",
        "label": "보석 10개",
        "price_krw": 1100,
        "gem_amount": 10,
        "ad_off_hours": 0,
    },
    {
        "product_id": "gem_60_5500",
        "label": "보석 60개",
        "price_krw": 5500,
        "gem_amount": 60,
        "ad_off_hours": 0,
    },
    {
        "product_id": "gem_300_22000",
        "label": "보석 300개",
        "price_krw": 22000,
        "gem_amount": 300,
        "ad_off_hours": 0,
    },
    {
        "product_id": "pro_monthly",
        "label": "프로 구독 (월 11,000원)",
        "price_krw": 11000,
        "gem_amount": 150,
        "ad_off_hours": 0,
        "type": "subscription",
    },
]

PRODUCT_MAP = {p["product_id"]: p for p in PRODUCTS}

# ── Pro 구독 ──────────────────────────────────────────────
# 월 150개를 한 번에 주지 않고 하루치씩 나눠 지급한다. 중도 해지 시점에 '경과일만큼만
# 지급된' 상태가 되므로 잔여기간을 일할로 환불할 수 있다.
PRO_PERIOD_DAYS = 30
PRO_PRICE_KRW = PRODUCT_MAP["pro_monthly"]["price_krw"]
PRO_DAILY_GEM = PRODUCT_MAP["pro_monthly"]["gem_amount"] // PRO_PERIOD_DAYS


class CashRateResponse(BaseModel):
    """GET /credit/cash-rate 응답"""
    cash_rate_krw: float          # 캐시 시세 (보석 1개당 KRW)
    revenue_rate: int             # 크리에이터 수익률 (%)
    expected_royalty_krw: float   # 예상 로열티 (보석 1개 소비 시 크리에이터 수익)
    date: str                     # 기준일 (YYYY-MM-DD)
    updated_at: str               # 마지막 업데이트 (ISO 8601)


# ── 토스페이먼츠 (웹 결제) ─────────────────────────────────

class TossPrepareRequest(BaseModel):
    """POST /credit/toss-prepare 요청"""
    product_id: str


class TossPrepareResponse(BaseModel):
    """POST /credit/toss-prepare 응답"""
    order_id: str           # 주문 ID (UUID)
    product_id: str
    amount: int             # 결제 금액 (원)
    order_name: str         # 주문명 (예: "보석 10개")
    customer_email: str | None = None
    customer_name: str | None = None


class TossConfirmRequest(BaseModel):
    """POST /credit/toss-confirm 요청"""
    order_id: str           # 준비 단계에서 받은 주문 ID
    payment_key: str        # 토스페이먼츠에서 발급한 결제 키
    amount: int             # 결제 금액 (위변조 방지 검증용)


class TossConfirmResponse(BaseModel):
    """POST /credit/toss-confirm 응답"""
    product_id: str
    gem_balance: int
    message: str


# ── 환불 ──────────────────────────────────────────────────

class GemRefundRequest(BaseModel):
    """POST /credit/refund-gem 요청"""
    order_id: str           # 환불할 주문 ID (toss_orders 또는 purchases)
    reason: str | None = None


class GemRefundResponse(BaseModel):
    """POST /credit/refund-gem 응답"""
    refunded: bool
    refund_amount_krw: int
    gem_deducted: int
    gem_balance: int
    message: str


class SubscriptionCancelRequest(BaseModel):
    """POST /subscription/cancel 요청"""
    subscription_id: str | None = None  # 구독 ID (선택)


class SubscriptionCancelResponse(BaseModel):
    """POST /subscription/cancel 응답"""
    canceled: bool
    cancel_type: str        # "prorated_refund" (잔여기간 일할 환불 후 즉시 종료)
    expires_at: str | None  # 혜택 만료 시점 (ISO 8601)
    used_days: int          # 제공이 끝난 일수 (결제 당일이 1일차)
    remaining_days: int     # 환불 대상 잔여일
    refund_amount_krw: int  # 잔여기간 일할 환불액
    message: str

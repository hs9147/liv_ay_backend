from pydantic import BaseModel, Field
from typing import Literal, Optional
from datetime import datetime
from enum import Enum


class RevenueRate(int, Enum):
    """콘텐츠 점수 순위별 수익률"""
    BASE   = 5    # 기본 (전체)
    TOP100 = 10   # Top 100
    TOP20  = 20   # Top 20
    TOP3   = 30   # Top 3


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
MIN_CASHOUT_COIN = 10000   # 최소 환금 코인


class RevenueRecord(BaseModel):
    """
    Firestore revenue/{uid}/records/{recordId}
    크리에이터 수익 개별 기록
    """
    record_id: str
    uid: str                          # 크리에이터 uid
    content_id: str
    consumer_uid: str                 # 소비자 uid
    consumer_ip: Optional[str]        # 정산 제외 검사용
    consumer_device_id: Optional[str]

    coin_consumed: int                # 소비자가 소비한 코인
    coin_type: str                    # "paid" | "free" (무료 코인 제외)
    revenue_rate: int                 # 수익률 (5/10/20/30)
    revenue_coin: int                 # 실제 수익 코인
    is_excluded: bool = False         # 정산 제외 여부
    exclude_reason: Optional[str] = None  # "same_ip" | "same_device"

    created_at: datetime


class SettlementSummary(BaseModel):
    """GET /credit/revenue 응답"""
    total_revenue_coin: int       # 누적 수익 코인 (제외분 포함)
    cashable_coin: int            # 현금화 가능 코인 (유료 소비분만)
    pending_coin: int             # 정산 대기 코인
    excluded_coin: int            # 제외된 코인 (동일 IP/기기)
    revenue_rate: int             # 현재 수익률
    rank: Optional[int]           # 현재 콘텐츠 점수 순위
    next_rank_threshold: Optional[int]  # 다음 등급까지 필요 순위


class CashoutRequest(BaseModel):
    coin_amount: int = Field(..., ge=MIN_CASHOUT_COIN)
    bank_code: str
    account_number: str
    account_holder: str
    resident_number_last: str = Field(..., min_length=7, max_length=7)  # 원천징수용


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
    GEM_SMALL  = "gem_small"   # 500캐시 = 11보석
    GEM_LARGE  = "gem_large"   # 5000캐시 = 120보석
    COIN_SMALL = "coin_small"  # 500캐시 = 1200코인


CASH_PURCHASE_PRODUCTS: dict[CashPurchaseType, dict] = {
    CashPurchaseType.GEM_SMALL:  {"cash_cost": 500,  "gem": 11,   "coin": 0},
    CashPurchaseType.GEM_LARGE:  {"cash_cost": 5000, "gem": 120,  "coin": 0},
    CashPurchaseType.COIN_SMALL: {"cash_cost": 500,  "gem": 0,    "coin": 1200},
}


class CashPurchaseRequest(BaseModel):
    purchase_type: CashPurchaseType
    quantity: int = Field(default=1, ge=1, le=100)


# ── 상품 정의 (코드와 분리) ─────────────────────────────
PRODUCTS = [
    {
        "product_id": "gem_1_1100",
        "label": "1보석 + 1시간 광고 끄기",
        "price_krw": 1100,
        "gem_amount": 1,
        "ad_off_hours": 1,
    },
    {
        "product_id": "gem_6_5500",
        "label": "6보석 + 24시간 광고 끄기",
        "price_krw": 5500,
        "gem_amount": 6,
        "ad_off_hours": 24,
    },
    {
        "product_id": "gem_30_22000",
        "label": "30보석 + 7일 광고 끄기",
        "price_krw": 22000,
        "gem_amount": 30,
        "ad_off_hours": 168,
    },
    {
        "product_id": "pro_monthly",
        "label": "프로 구독 (월 29,000원 / 첫달 22,000원)",
        "price_krw": 29000,
        "first_month_price_krw": 22000,
        "gem_amount": 60,
        "ad_off_hours": 0,
    },
]

PRODUCT_MAP = {p["product_id"]: p for p in PRODUCTS}


class CashRateResponse(BaseModel):
    """GET /credit/cash-rate 응답"""
    cash_rate_krw: float          # 캐시 시세 (보석 1개당 KRW)
    revenue_rate: int             # 크리에이터 수익률 (%)
    expected_royalty_krw: float   # 예상 로열티 (보석 1개 소비 시 크리에이터 수익)
    date: str                     # 기준일 (YYYY-MM-DD)
    updated_at: str               # 마지막 업데이트 (ISO 8601)

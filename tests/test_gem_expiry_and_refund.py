"""보석 유효기간과 환불 산정 규칙.

토스페이 심사 보완 사항을 코드로 옮긴 것이라, 여기서 검증하는 값이 곧 환불정책
문서에 안내한 금액이어야 한다.
- 유상·무상 보석 모두 지급일로부터 1년
- 환불액 = 결제금액 − 이용분 차감액
- 이용분은 정가로 계산하되, 적용 할인율이 이용 비율에 비례해 커진다.
  0%에서 시작해 전량 이용 시 결제 시점의 할인율(예: 33.3%)에 도달하므로,
  전량 이용하면 차감액이 결제금액과 같아져 환불액이 정확히 0이 된다.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.core.errors import AppError
from app.models.settlement import (
    PRODUCTS,
    PRO_DAILY_GEM,
    PRO_PERIOD_DAYS,
    PRO_PRICE_KRW,
)
from app.shared.credit_engine import GEM_TTL, gem_lots_after
from app.domains.commerce.services.refund_service import (
    GEM_LIST_PRICE,
    RefundService,
    SubscriptionService,
    used_charge,
)

NOW = datetime(2026, 8, 18, tzinfo=timezone.utc)
PRO_LIST_TOTAL = PRO_PERIOD_DAYS * PRO_DAILY_GEM * GEM_LIST_PRICE  # 16,500원


def _applied_discount_rate(paid: int, list_total: float, used_ratio: float) -> float:
    """이용분에 실제로 적용된 할인율(%)."""
    listed = list_total * used_ratio
    if not listed:
        return 0.0
    return (1 - used_charge(paid, list_total, used_ratio) / listed) * 100


# ── 유효기간 ────────────────────────────────────────────────

def test_지급일로부터_1년이_지난_보석은_사라진다():
    lots = [
        {"amount": 100, "expires_at": NOW - timedelta(days=1)},   # 만료
        {"amount": 30, "expires_at": NOW + timedelta(days=10)},
    ]
    live, balance = gem_lots_after(lots, 130, 0, NOW)

    assert balance == 30
    assert len(live) == 1


def test_새로_지급한_보석은_1년_뒤에_만료된다():
    live, balance = gem_lots_after([], 0, 50, NOW)

    assert balance == 50
    assert live[0]["expires_at"] == NOW + GEM_TTL


def test_차감은_먼저_만료되는_보석부터_가져간다():
    lots = [
        {"amount": 10, "expires_at": NOW + timedelta(days=300)},
        {"amount": 10, "expires_at": NOW + timedelta(days=5)},    # 이쪽이 먼저 나가야 한다
    ]
    live, balance = gem_lots_after(lots, 20, -10, NOW)

    assert balance == 10
    assert [lot["expires_at"] for lot in live] == [NOW + timedelta(days=300)]


def test_로트가_없던_기존_계정은_지금부터_1년을_받는다():
    """이미 지급된 보석을 소급해서 소멸시키지 않는다."""
    live, balance = gem_lots_after(None, 40, 0, NOW)

    assert balance == 40
    assert live[0]["expires_at"] == NOW + GEM_TTL


def test_구매로_받은_보석에는_주문번호가_남는다():
    """환불 때 그 주문의 남은 수량만 세기 위한 표시다."""
    live, _ = gem_lots_after([], 0, 300, NOW, order_id="order-1")

    assert live[0]["order_id"] == "order-1"


def test_무상_지급_보석에는_주문번호가_없다():
    live, _ = gem_lots_after([], 0, 10, NOW)

    assert "order_id" not in live[0]


def test_만료를_걷어낸_잔액보다_많이_쓸_수_없다():
    lots = [{"amount": 100, "expires_at": NOW - timedelta(days=1)}]

    with pytest.raises(AppError):
        gem_lots_after(lots, 100, -1, NOW)


# ── 적용 할인율 (산정 기준의 핵심) ──────────────────────────

@pytest.mark.parametrize("used_days,expected_rate", [
    (0, 0.0), (10, 11.1), (20, 22.2), (30, 33.3),
])
def test_Pro_적용_할인율은_이용일수에_비례해_커진다(used_days, expected_rate):
    """0일 0% → 30일 33.3%. 끝까지 이용해야 할인을 온전히 받는다."""
    rate = _applied_discount_rate(PRO_PRICE_KRW, PRO_LIST_TOTAL, used_days / PRO_PERIOD_DAYS)

    assert round(rate, 1) == expected_rate


@pytest.mark.parametrize("used,expected_rate", [
    (0, 0.0), (100, 11.1), (200, 22.2), (300, 33.3),
])
def test_젬_적용_할인율은_사용량에_비례해_커진다(used, expected_rate):
    """젬도 같은 원칙 — 300개 중 100개 사용이면 할인율 11.1%."""
    paid, qty = 22000, 300
    rate = _applied_discount_rate(paid, qty * GEM_LIST_PRICE, used / qty)

    assert round(rate, 1) == expected_rate


def test_전량_이용하면_차감액이_결제금액과_같아진다():
    """모든 상품에서 환불액이 정확히 0이 되어야 한다(잔여분 무상 소멸 없음)."""
    for product in PRODUCTS:
        list_total = product["gem_amount"] * GEM_LIST_PRICE
        assert used_charge(product["price_krw"], list_total, 1.0) == product["price_krw"]


# ── 보석 구매 환불 ──────────────────────────────────────────

def _refund_service(balance_after_use: int, confirmed_at: datetime):
    """주문 1건과 잔액만 대역으로 채운 RefundService."""
    svc = RefundService.__new__(RefundService)

    order = MagicMock()
    order.exists = True
    order.to_dict.return_value = {
        "uid": "u1",
        "status": "confirmed",
        "confirmed_at": confirmed_at,
        "product_id": "gem_300_22000",
    }
    missing = MagicMock()
    missing.exists = False

    def collection(name):
        col = MagicMock()
        col.document.return_value.get.return_value = order if name == "toss_orders" else missing
        return col

    svc.db = MagicMock()
    svc.db.collection.side_effect = collection
    svc.credit_engine = MagicMock()
    svc.credit_engine.order_gem_remaining.return_value = (balance_after_use, True)
    svc.credit_engine.sweep_expired_gems.return_value = balance_after_use
    svc.credit_engine.apply_gem.return_value = {"balance_after": 0}
    return svc


@pytest.mark.asyncio
async def test_일부만_쓴_경우_이용분만_차감하고_환불한다():
    """300개 22,000원 중 100개 사용 → 할인율 11.1%, 차감 9,778원."""
    svc = _refund_service(balance_after_use=200, confirmed_at=datetime.now(timezone.utc))

    result = await svc.refund_gem_purchase("u1", "order-1")

    assert result["gem_deducted"] == 200
    assert result["refund_amount_krw"] == 12222


@pytest.mark.asyncio
async def test_전량_미사용이면_결제금액_전액을_환불한다():
    svc = _refund_service(balance_after_use=300, confirmed_at=datetime.now(timezone.utc))

    result = await svc.refund_gem_purchase("u1", "order-1")

    assert result["refund_amount_krw"] == 22000
    assert result["gem_deducted"] == 300


@pytest.mark.asyncio
async def test_남은_보석이_없으면_환불하지_않는다():
    svc = _refund_service(balance_after_use=0, confirmed_at=datetime.now(timezone.utc))

    with pytest.raises(AppError) as exc:
        await svc.refund_gem_purchase("u1", "order-1")
    assert exc.value.code == "GEM_ALREADY_USED"


@pytest.mark.asyncio
async def test_다른_경로로_받은_보석으로_환불_수량을_메울_수_없다():
    """무상 지급분으로 잔액을 채워도 이 주문의 남은 수량만 환불 대상이다.

    잔액만 보면 '산 만큼 다 쓰고 전액 환불'을 무제한 반복할 수 있다.
    """
    svc = _refund_service(balance_after_use=0, confirmed_at=datetime.now(timezone.utc))
    svc.credit_engine.order_gem_remaining.return_value = (0, True)   # 이 주문 잔량 0
    svc.credit_engine.sweep_expired_gems.return_value = 300          # 잔액은 넉넉

    with pytest.raises(AppError) as exc:
        await svc.refund_gem_purchase("u1", "order-1")
    assert exc.value.code == "GEM_ALREADY_USED"


@pytest.mark.asyncio
async def test_7일이_지나면_환불하지_않는다():
    svc = _refund_service(
        balance_after_use=300,
        confirmed_at=datetime.now(timezone.utc) - timedelta(days=8),
    )

    with pytest.raises(AppError) as exc:
        await svc.refund_gem_purchase("u1", "order-1")
    assert exc.value.code == "REFUND_PERIOD_EXPIRED"


# ── Pro 구독 해지 ───────────────────────────────────────────

def _subscription_service(started_at: datetime | None, plan: str = "pro"):
    svc = SubscriptionService.__new__(SubscriptionService)
    user_doc = MagicMock()
    user_doc.exists = True
    user_doc.to_dict.return_value = {
        "subscription": {"plan": plan, "started_at": started_at},
    }
    svc.db = MagicMock()
    svc.db.collection.return_value.document.return_value.get.return_value = user_doc
    return svc


@pytest.mark.parametrize("used_days,expected_refund", [
    (1, 10456),   # 할인율 1.1%
    (10, 6111),   # 할인율 11.1%
    (20, 2444),   # 할인율 22.2%
    (30, 0),      # 할인율 33.3% — 전량 이용
])
@pytest.mark.asyncio
async def test_해지하면_이용일수만큼_차감하고_환불한다(used_days, expected_refund):
    started = datetime.now(timezone.utc) - timedelta(days=used_days - 1)
    svc = _subscription_service(started)

    result = await svc.cancel_subscription("u1")

    assert result["used_days"] == used_days
    assert result["remaining_days"] == PRO_PERIOD_DAYS - used_days
    assert result["refund_amount_krw"] == expected_refund


@pytest.mark.asyncio
async def test_해지하면_구독을_그_자리에서_끝낸다():
    """잔여기간을 환불하므로 혜택을 더 주지 않는다."""
    svc = _subscription_service(datetime.now(timezone.utc) - timedelta(days=1))

    await svc.cancel_subscription("u1")

    updated = svc.db.collection.return_value.document.return_value.update.call_args[0][0]
    assert updated["subscription.plan"] == "free"


@pytest.mark.asyncio
async def test_구독자가_아니면_해지할_수_없다():
    svc = _subscription_service(datetime.now(timezone.utc), plan="free")

    with pytest.raises(AppError) as exc:
        await svc.cancel_subscription("u1")
    assert exc.value.code == "NOT_SUBSCRIBED"


def test_일일_지급량이_월_지급량과_맞는다():
    """하루치 × 30일이 월 150개가 아니면 일할 환불 근거가 무너진다."""
    assert PRO_DAILY_GEM * PRO_PERIOD_DAYS == 150

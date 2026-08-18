"""보석 유효기간과 환불 산정 규칙.

토스페이 심사 보완 사항을 코드로 옮긴 것이라, 여기서 검증하는 값이 곧 환불정책
문서에 안내한 금액이어야 한다.
- 유상·무상 보석 모두 지급일로부터 1년
- 보석 구매 환불: 미사용분만, 실제 결제금액을 안분(패키지 할인율 반영)
- Pro 구독 해지: 잔여일 일할 환불 후 즉시 종료
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.core.errors import AppError
from app.models.settlement import PRO_DAILY_GEM, PRO_PERIOD_DAYS, PRO_PRICE_KRW
from app.shared.credit_engine import GEM_TTL, gem_lots_after
from app.domains.commerce.services.refund_service import RefundService, SubscriptionService

NOW = datetime(2026, 8, 18, tzinfo=timezone.utc)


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


def test_만료를_걷어낸_잔액보다_많이_쓸_수_없다():
    lots = [{"amount": 100, "expires_at": NOW - timedelta(days=1)}]

    with pytest.raises(AppError):
        gem_lots_after(lots, 100, -1, NOW)


# ── 보석 구매 환불 (안분) ───────────────────────────────────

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
    svc.credit_engine.sweep_expired_gems.return_value = balance_after_use
    svc.credit_engine.apply_gem.return_value = {"balance_after": 0}
    return svc


@pytest.mark.asyncio
async def test_일부만_쓴_경우_미사용분을_결제금액으로_안분한다():
    """300개 22,000원 중 100개 사용 → 미사용 200개 → 22,000 × 200/300."""
    svc = _refund_service(balance_after_use=200, confirmed_at=datetime.now(timezone.utc))

    result = await svc.refund_gem_purchase("u1", "order-1")

    assert result["gem_deducted"] == 200
    assert result["refund_amount_krw"] == round(22000 * 200 / 300)
    # 정가(110원/개)로 계산하면 22,000원이 되어 결제금액 전액이 나간다.
    assert result["refund_amount_krw"] < 200 * 110


@pytest.mark.parametrize("used", [0, 1, 100, 150, 299])
@pytest.mark.asyncio
async def test_환불액은_전체금액에서_사용분을_할인단가로_차감한_값이다(used):
    """환불 비율만큼 할인율도 그대로 반영된다.

    전액(100%) 환불이면 할인율도 100%, 절반(50%)만 환불되면 할인율도 50%가
    반영되어야 한다. 미사용분 안분과 '사용분을 할인 적용 단가로 차감'은 같은 값이다.
    """
    paid, qty = 22000, 300
    svc = _refund_service(balance_after_use=qty - used, confirmed_at=datetime.now(timezone.utc))

    result = await svc.refund_gem_purchase("u1", "order-1")

    assert result["refund_amount_krw"] == paid - round(used * paid / qty)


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
async def test_7일이_지나면_환불하지_않는다():
    svc = _refund_service(
        balance_after_use=300,
        confirmed_at=datetime.now(timezone.utc) - timedelta(days=8),
    )

    with pytest.raises(AppError) as exc:
        await svc.refund_gem_purchase("u1", "order-1")
    assert exc.value.code == "REFUND_PERIOD_EXPIRED"


# ── Pro 구독 해지 (일할) ────────────────────────────────────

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


@pytest.mark.asyncio
async def test_해지하면_잔여일만큼_일할로_환불한다():
    """10일차에 해지 → 사용 10일, 잔여 20일."""
    started = datetime.now(timezone.utc) - timedelta(days=9)
    svc = _subscription_service(started)

    result = await svc.cancel_subscription("u1")

    assert result["used_days"] == 10
    assert result["remaining_days"] == PRO_PERIOD_DAYS - 10
    assert result["refund_amount_krw"] == round(
        PRO_PRICE_KRW * (PRO_PERIOD_DAYS - 10) / PRO_PERIOD_DAYS
    )


@pytest.mark.parametrize("used_days", [1, 7, 10, 15, 29, 30])
@pytest.mark.asyncio
async def test_구독_환불액은_전체금액에서_사용일수를_일할단가로_차감한_값이다(used_days):
    """젬과 같은 방식 — 이용분을 일할 계산된 할인 적용 단가로 차감한다.

    개별 상품 정가가 아닌 결제금액을 30일로 나눈 단가로 차감하므로, 중도 해지를
    이유로 할인 혜택을 회수하지 않는다.
    """
    started = datetime.now(timezone.utc) - timedelta(days=used_days - 1)
    svc = _subscription_service(started)

    result = await svc.cancel_subscription("u1")

    assert result["used_days"] == used_days
    assert result["refund_amount_krw"] == PRO_PRICE_KRW - round(
        used_days * PRO_PRICE_KRW / PRO_PERIOD_DAYS
    )


@pytest.mark.asyncio
async def test_해지하면_구독을_그_자리에서_끝낸다():
    """잔여기간을 환불하므로 혜택을 더 주지 않는다."""
    svc = _subscription_service(datetime.now(timezone.utc) - timedelta(days=1))

    await svc.cancel_subscription("u1")

    updated = svc.db.collection.return_value.document.return_value.update.call_args[0][0]
    assert updated["subscription.plan"] == "free"


@pytest.mark.asyncio
async def test_결제_당일_해지는_하루치만_제한다():
    svc = _subscription_service(datetime.now(timezone.utc))

    result = await svc.cancel_subscription("u1")

    assert result["used_days"] == 1
    assert result["refund_amount_krw"] == round(
        PRO_PRICE_KRW * (PRO_PERIOD_DAYS - 1) / PRO_PERIOD_DAYS
    )


@pytest.mark.asyncio
async def test_기간이_다_지났으면_환불액이_없다():
    svc = _subscription_service(datetime.now(timezone.utc) - timedelta(days=PRO_PERIOD_DAYS))

    result = await svc.cancel_subscription("u1")

    assert result["remaining_days"] == 0
    assert result["refund_amount_krw"] == 0


@pytest.mark.asyncio
async def test_구독자가_아니면_해지할_수_없다():
    svc = _subscription_service(datetime.now(timezone.utc), plan="free")

    with pytest.raises(AppError) as exc:
        await svc.cancel_subscription("u1")
    assert exc.value.code == "NOT_SUBSCRIBED"


def test_일일_지급량이_월_지급량과_맞는다():
    """하루치 × 30일이 월 150개가 아니면 일할 환불 근거가 무너진다."""
    assert PRO_DAILY_GEM * PRO_PERIOD_DAYS == 150

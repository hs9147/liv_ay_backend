"""B4: credit_guard.charge — 선차감/자동환불 가드 검증."""
import asyncio

import pytest
from unittest.mock import MagicMock

from app.core.errors import AppError
from app.models.transaction import TransactionType
from app.services.credit_guard import charge


def _engine(tx_id="tx-1", balance_after=8):
    engine = MagicMock()
    engine.apply_coin.return_value = {"tx_id": tx_id, "balance_after": balance_after}
    engine.apply_gem.return_value = {"tx_id": tx_id, "balance_after": balance_after}
    return engine


@pytest.mark.asyncio
async def test_success_charges_once_no_refund():
    engine = _engine()
    async with charge(
        engine, uid="u1", amount=2, currency="gem",
        tx_type=TransactionType.BGM_GEN, refund_type=TransactionType.BGM_GEN_REFUND,
        content_id="c1",
    ) as tx:
        assert tx["balance_after"] == 8

    engine.apply_gem.assert_called_once_with(
        uid="u1", amount=-2, rate=0, tx_type=TransactionType.BGM_GEN, content_id="c1"
    )


@pytest.mark.asyncio
async def test_exception_refunds_with_paired_type_and_reraises():
    engine = _engine()
    with pytest.raises(RuntimeError, match="boom"):
        async with charge(
            engine, uid="u1", amount=3, currency="coin",
            tx_type=TransactionType.TTS, refund_type=TransactionType.TTS_REFUND,
        ):
            raise RuntimeError("boom")

    assert engine.apply_coin.call_count == 2
    refund_call = engine.apply_coin.call_args_list[1]
    assert refund_call.kwargs["amount"] == 3
    assert refund_call.kwargs["tx_type"] == TransactionType.TTS_REFUND


@pytest.mark.asyncio
async def test_cancellation_also_refunds():
    engine = _engine()
    with pytest.raises(asyncio.CancelledError):
        async with charge(
            engine, uid="u1", amount=2, currency="gem",
            tx_type=TransactionType.BGM_GEN, refund_type=TransactionType.BGM_GEN_REFUND,
        ):
            raise asyncio.CancelledError()

    assert engine.apply_gem.call_count == 2


@pytest.mark.asyncio
async def test_refund_failure_does_not_mask_original_error():
    engine = _engine()
    engine.apply_coin.side_effect = [
        {"tx_id": "tx-1", "balance_after": 5},  # 차감 성공
        AppError("USER_NOT_FOUND"),             # 환불 실패
    ]
    with pytest.raises(RuntimeError, match="original"):
        async with charge(
            engine, uid="u1", amount=1, currency="coin",
            tx_type=TransactionType.TTS, refund_type=TransactionType.TTS_REFUND,
        ):
            raise RuntimeError("original")


@pytest.mark.asyncio
async def test_insufficient_balance_propagates_without_refund():
    engine = _engine()
    engine.apply_gem.side_effect = AppError("INSUFFICIENT_GEM_BALANCE")
    with pytest.raises(ValueError):
        async with charge(
            engine, uid="u1", amount=2, currency="gem",
            tx_type=TransactionType.BGM_GEN, refund_type=TransactionType.BGM_GEN_REFUND,
        ):
            pass  # 진입 자체가 안 됨

    engine.apply_gem.assert_called_once()


class TestRefundCredit:
    def test_refund_calls_apply_with_positive_amount(self):
        from app.services.credit_guard import refund_credit
        engine = _engine()
        refund_credit(engine, "u1", 3, "gem", TransactionType.BGM_GEN_REFUND, content_id="c1")
        engine.apply_gem.assert_called_once_with(
            uid="u1", amount=3, rate=0,
            tx_type=TransactionType.BGM_GEN_REFUND, content_id="c1",
        )

    def test_refund_normalizes_negative_amount(self):
        from app.services.credit_guard import refund_credit
        engine = _engine()
        refund_credit(engine, "u1", -2, "gem", TransactionType.BGM_GEN_REFUND)
        assert engine.apply_gem.call_args.kwargs["amount"] == 2

    def test_refund_failure_is_swallowed(self):
        from app.services.credit_guard import refund_credit
        engine = _engine()
        engine.apply_gem.side_effect = RuntimeError("firestore down")
        # 환불 실패는 예외를 던지지 않고 로깅만 (원 흐름 보호)
        refund_credit(engine, "u1", 1, "gem", TransactionType.TTS_REFUND)

    def test_coin_currency_routes_to_apply_coin(self):
        from app.services.credit_guard import refund_credit
        engine = _engine()
        refund_credit(engine, "u1", 5, "coin", TransactionType.TTS_REFUND)
        engine.apply_coin.assert_called_once()
        engine.apply_gem.assert_not_called()

"""멀티 행동 코인 과금 — 선택지와 커스텀 입력의 단가 구분."""
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.game.services.game_service import (
    CUSTOM_TEXT_COIN_COST, FREE_PLAY_COIN_COST, TEXT_COIN_COST,
)
from app.domains.game.services.party_service import (
    _charge_coin, _charge_party_members, _is_custom_action,
)
from app.models.monitor import RequestType
from app.models.party import ActionSubmitRequest


def _db_with_balance(balance: int = 1000):
    db = MagicMock()
    return db


def _charged_amount(uid, is_custom, free_play=False) -> int:
    """apply_coin에 넘어간 차감액(절댓값)을 돌려준다."""
    with patch("app.shared.credit_engine.CreditEngine") as engine:
        engine.return_value.apply_coin.return_value = {"balance_after": 0}
        amount, _, _ = _charge_coin(
            MagicMock(), uid, is_custom, "c1", free_play=free_play,
        )
        called = engine.return_value.apply_coin.call_args.kwargs["amount"]
    assert amount == -called
    return amount


class TestChoiceIsNotChargedAsCustomText:
    """실제로 겪은 버그: choice_text가 "["로 시작하는지로 커스텀을 추론했는데,
    선택지를 골라도 선택지 본문이 그대로 넘어와 전부 커스텀으로 판정됐다.
    3코인짜리 선택지가 10코인으로 청구됐다."""

    def test_choice_costs_text_price(self):
        assert _charged_amount("u1", is_custom=False) == TEXT_COIN_COST

    def test_custom_text_costs_custom_price(self):
        assert _charged_amount("u1", is_custom=True) == CUSTOM_TEXT_COIN_COST

    def test_free_play_choice_costs_free_play_price(self):
        assert _charged_amount("u1", is_custom=False, free_play=True) == FREE_PLAY_COIN_COST

    def test_free_play_does_not_discount_custom_text(self):
        assert _charged_amount("u1", is_custom=True, free_play=True) == CUSTOM_TEXT_COIN_COST


class TestIsCustomAction:
    def test_choice_id_is_not_custom(self):
        assert _is_custom_action(ActionSubmitRequest(choice_id=2)) is False

    def test_custom_text_is_custom(self):
        assert _is_custom_action(ActionSubmitRequest(custom_text="문을 연다")) is True


class TestChargePartyMembers:
    def _run(self, members_actions, side_effect=None):
        with patch("app.domains.game.services.party_service._charge_coin") as charge:
            charge.side_effect = side_effect or (
                lambda db, uid, is_custom, cid, free_play=False: (
                    CUSTOM_TEXT_COIN_COST if is_custom else TEXT_COIN_COST, is_custom, 0,
                )
            )
            with patch("app.domains.game.services.party_service._refund_party_members") as refund:
                try:
                    result = _charge_party_members(MagicMock(), members_actions, "c1")
                except AppError:
                    return None, charge, refund
            return result, charge, refund

    def test_uses_recorded_is_custom_per_member(self):
        charges, _, _ = self._run([
            {"uid": "a", "choice_text": "문을 연다", "is_custom": False},
            {"uid": "b", "choice_text": "직접 쓴 행동", "is_custom": True},
        ])
        assert charges["a"]["amount"] == TEXT_COIN_COST
        assert charges["b"]["amount"] == CUSTOM_TEXT_COIN_COST

    def test_synthetic_hint_without_uid_is_skipped(self):
        charges, charge, _ = self._run([
            {"uid": "a", "choice_text": "문을 연다", "is_custom": False},
            {"uid": "", "choice_text": "[3분 경과: 큰 변화]", "is_custom": False},
        ])
        assert set(charges) == {"a"}
        assert charge.call_count == 1

    def test_legacy_queue_item_without_flag_uses_choice_price(self):
        """수정 이전에 큐에 쌓인 항목은 is_custom이 없다 — 과다청구보다 과소청구가 안전."""
        charges, _, _ = self._run([{"uid": "a", "choice_text": "문을 연다"}])
        assert charges["a"]["amount"] == TEXT_COIN_COST

    def test_partial_failure_refunds_on_non_app_error(self):
        """AppError만 잡으면 Firestore 오류에서 앞서 차감된 멤버가 유실된다."""
        def flaky(db, uid, is_custom, cid, free_play=False):
            if uid == "b":
                raise RuntimeError("firestore deadline exceeded")
            return TEXT_COIN_COST, is_custom, 0

        with patch("app.domains.game.services.party_service._charge_coin", side_effect=flaky), \
             patch("app.domains.game.services.party_service._refund_party_members") as refund:
            with pytest.raises(RuntimeError):
                _charge_party_members(
                    MagicMock(),
                    [{"uid": "a", "is_custom": False}, {"uid": "b", "is_custom": False}],
                    "c1",
                )
        assert set(refund.call_args[0][1]) == {"a"}

    def test_partial_failure_refunds_already_charged(self):
        def flaky(db, uid, is_custom, cid, free_play=False):
            if uid == "b":
                raise AppError("INSUFFICIENT_COIN_BALANCE")
            return TEXT_COIN_COST, is_custom, 0

        _, _, refund = self._run(
            [{"uid": "a", "is_custom": False}, {"uid": "b", "is_custom": False}],
            side_effect=flaky,
        )
        refunded = refund.call_args[0][1]
        assert set(refunded) == {"a"}


class TestMultiUsageAccounting:
    """멀티에는 한도 검사·사용량 기록이 아예 없어서 한도를 무제한 우회할 수 있었고,
    AI 비용이 서버 예산 캡에 집계되지 않았다."""

    def test_shared_usage_counts_each_user_but_budget_once(self):
        from app.shared.monitor_service import MonitorService

        svc = MonitorService(MagicMock())
        with patch.object(svc, "_check_and_increment_user") as inc, \
             patch.object(svc, "_add_server_cost") as cost, \
             patch("app.shared.monitor_service._get_user_tier_from_db",
                   return_value=("free", {})):
            svc.record_shared_usage(["a", "b", "c"], RequestType.GAME_NEXT, 9.0)

        assert inc.call_count == 3, "한도는 멤버마다 1건씩"
        assert cost.call_count == 1, "예산은 AI 호출 1건분만 — 인원수배로 부풀면 안 된다"
        assert cost.call_args[0][1] == 9.0

    def test_duplicate_uids_counted_once(self):
        from app.shared.monitor_service import MonitorService

        svc = MonitorService(MagicMock())
        with patch.object(svc, "_check_and_increment_user") as inc, \
             patch.object(svc, "_add_server_cost"), \
             patch("app.shared.monitor_service._get_user_tier_from_db",
                   return_value=("free", {})):
            svc.record_shared_usage(["a", "a", ""], RequestType.GAME_NEXT, 1.0)
        assert inc.call_count == 1

    def test_failure_is_non_critical(self):
        from app.shared.monitor_service import MonitorService

        svc = MonitorService(MagicMock())
        with patch.object(svc, "_check_and_increment_user", side_effect=RuntimeError("boom")), \
             patch("app.shared.monitor_service._get_user_tier_from_db",
                   return_value=("free", {})):
            svc.record_shared_usage(["a"], RequestType.GAME_NEXT)  # 예외가 새지 않는다


class TestSubmitActionChecksLimit:
    def test_submit_action_calls_check_limit_before_moderation(self):
        """모더레이션도 AI 호출이므로 한도 초과 유저에게 비용이 나가면 안 된다."""
        import inspect
        from app.domains.game.services.party_service import PartyService

        src = inspect.getsource(PartyService.submit_action)
        assert "check_limit" in src, "멀티 행동 제출에 일일 한도 검사가 없다"
        assert src.index("check_limit") < src.index("moderation_service"), \
            "한도 검사가 모더레이션(자체 AI 호출)보다 뒤에 있다"


class TestChargeErrorCodeIsPreserved:
    """AppError는 ValueError의 하위 클래스라, except ValueError로 뭉뚱그리면
    계정 문제까지 "코인이 부족합니다"로 바뀐다."""

    def _raise_from_apply_coin(self, exc):
        with patch("app.shared.credit_engine.CreditEngine") as engine:
            engine.return_value.apply_coin.side_effect = exc
            with pytest.raises(AppError) as caught:
                _charge_coin(MagicMock(), "u1", False, "c1")
        return caught.value.code

    def test_user_not_found_keeps_its_code(self):
        assert self._raise_from_apply_coin(AppError("USER_NOT_FOUND")) == "USER_NOT_FOUND"

    def test_insufficient_balance_keeps_its_code(self):
        assert self._raise_from_apply_coin(
            AppError("INSUFFICIENT_COIN_BALANCE")
        ) == "INSUFFICIENT_COIN_BALANCE"

    def test_plain_value_error_becomes_insufficient_balance(self):
        assert self._raise_from_apply_coin(ValueError("잔액 부족")) == "INSUFFICIENT_COIN_BALANCE"

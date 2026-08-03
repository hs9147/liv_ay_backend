"""B1: AI 비용 관측 — gemini_cost_krw 헬퍼, log_request is_estimated,
server_budget by_type 롤업 검증."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import AppError

from app.models.monitor import (
    GEMINI_INPUT_KRW_PER_TOKEN,
    GEMINI_OUTPUT_KRW_PER_TOKEN,
    RequestType,
    COST_KRW,
    gemini_cost_krw,
)
from app.shared.monitor_service import MonitorService


class TestGeminiCostKrw:
    def test_none_usage_returns_zero(self):
        assert gemini_cost_krw(None) == 0.0

    def test_computes_input_and_output(self):
        usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=500)
        expected = 1000 * GEMINI_INPUT_KRW_PER_TOKEN + 500 * GEMINI_OUTPUT_KRW_PER_TOKEN
        assert gemini_cost_krw(usage) == expected

    def test_missing_fields_treated_as_zero(self):
        usage = SimpleNamespace(prompt_token_count=None, candidates_token_count=None)
        assert gemini_cost_krw(usage) == 0.0


class TestLogRequest:
    def _svc(self):
        db = MagicMock()
        return MonitorService(db), db

    def _written_doc(self, db) -> dict:
        return db.collection.return_value.document.return_value.set.call_args[0][0]

    def test_actual_cost_marks_not_estimated(self):
        svc, db = self._svc()
        svc.log_request("u1", RequestType.CONTENT_EVAL, success=True, actual_cost_krw=1.23)
        doc = self._written_doc(db)
        assert doc["cost_krw"] == 1.23
        assert doc["is_estimated"] is False

    def test_zero_cost_falls_back_to_estimate(self):
        svc, db = self._svc()
        svc.log_request("u1", RequestType.CONTENT_EXTRACT, success=True)
        doc = self._written_doc(db)
        assert doc["cost_krw"] == COST_KRW[RequestType.CONTENT_EXTRACT]
        assert doc["is_estimated"] is True


class TestServerBudgetByType:
    def test_add_server_cost_rolls_up_by_type(self):
        db = MagicMock()
        svc = MonitorService(db)
        svc._add_server_cost("2026-07-11", 7.0, RequestType.GAME_NEXT)

        payload, kwargs = db.collection.return_value.document.return_value.set.call_args
        payload = payload[0]
        assert kwargs == {"merge": True}
        by_type = payload["by_type"]
        assert set(by_type) == {"game_next_krw", "game_next_count"}

    def test_add_server_cost_without_type_has_no_rollup(self):
        db = MagicMock()
        svc = MonitorService(db)
        svc._add_server_cost("2026-07-11", 7.0)

        payload = db.collection.return_value.document.return_value.set.call_args[0][0]
        assert "by_type" not in payload

    def test_record_usage_passes_request_type(self):
        db = MagicMock()
        svc = MonitorService(db)
        with patch.object(svc, "_check_and_increment_user"), \
             patch.object(svc, "_add_server_cost") as add_cost, \
             patch("app.shared.monitor_service._get_user_tier_from_db",
                   return_value=("user", {})):
            svc.record_usage("u1", RequestType.TTS, actual_cost_krw=3.0)
        add_cost.assert_called_once_with(add_cost.call_args[0][0], 3.0, RequestType.TTS)


class TestBudgetBlockIsNotErasedByAccumulation:
    """예산 누적이 차단 플래그를 지우면 상한이 동작하지 않는다."""

    def test_accumulation_does_not_write_is_blocked_false(self):
        db = MagicMock()
        svc = MonitorService(db)
        svc._add_server_cost("2026-07-11", 7.0, RequestType.GAME_NEXT)

        payload = db.collection.return_value.document.return_value.set.call_args[0][0]
        assert "is_blocked" not in payload, (
            "매 누적마다 is_blocked=False를 쓰면 초과로 세워둔 차단이 다음 턴에 지워진다"
        )


class TestRequestPathDoesNotReadBudget:
    """서버 예산은 사용자 요청을 블록하지 않는다 — 요청 경로는 프로세스 플래그만 본다."""

    def setup_method(self):
        import app.shared.monitor_service as m
        m._budget_blocked = ("", False)

    teardown_method = setup_method

    def test_check_limit_does_not_read_server_budget(self):
        import app.shared.monitor_service as m

        db = MagicMock()
        svc = MonitorService(db)
        with patch.object(svc, "_check_server_budget") as budget_read, \
             patch.object(svc, "_check_user_limit_only", return_value=41):
            remaining = svc.check_limit("u1", RequestType.GAME_NEXT, user_data={})

        budget_read.assert_not_called()
        assert remaining == 41
        assert m._budget_blocked == ("", False)

    def test_flag_blocks_only_for_its_own_date(self):
        import app.shared.monitor_service as m

        m._budget_blocked = ("2026-07-11", True)
        with pytest.raises(AppError):
            m._assert_budget_not_blocked("2026-07-11")
        # 날짜가 넘어가면 예산도 새로 시작한다 — 지난 초과가 오늘을 막으면 안 된다
        m._assert_budget_not_blocked("2026-07-12")

    def test_background_accumulation_sets_the_flag(self):
        import app.shared.monitor_service as m
        from app.models.monitor import SERVER_DAILY_BUDGET_KRW

        db = MagicMock()
        db.collection.return_value.document.return_value.get.return_value.to_dict.return_value = {
            "total_cost_krw": SERVER_DAILY_BUDGET_KRW + 1,
        }
        MonitorService(db)._add_server_cost("2026-07-11", 7.0, RequestType.GAME_NEXT)

        assert m._budget_blocked == ("2026-07-11", True)


class TestCheckLimitReusesUserDoc:
    """제재 확인이 이미 읽은 users 문서를 등급 조회가 다시 읽지 않는다."""

    def setup_method(self):
        import app.shared.monitor_service as m
        m._budget_blocked = ("", False)

    def test_user_data_skips_the_users_read(self):
        db = MagicMock()
        svc = MonitorService(db)
        with patch("app.shared.monitor_service._get_user_tier_from_db") as from_db, \
             patch.object(svc, "_check_user_limit_only", return_value=3):
            svc.check_limit("u1", RequestType.GAME_NEXT, user_data={"subscription": {"plan": "free"}})
        from_db.assert_not_called()

    def test_without_user_data_falls_back_to_reading(self):
        db = MagicMock()
        svc = MonitorService(db)
        with patch("app.shared.monitor_service._get_user_tier_from_db",
                   return_value=("free", {})) as from_db, \
             patch.object(svc, "_check_user_limit_only", return_value=3):
            svc.check_limit("u1", RequestType.GAME_NEXT)
        from_db.assert_called_once()


class TestRemainingQuota:
    """이어하기 등 아직 요청을 쓰지 않는 지점에서 잔여만 알려준다."""

    def _svc_with_count(self, count: int):
        db = MagicMock()
        snap = db.collection.return_value.document.return_value \
            .collection.return_value.document.return_value.get.return_value
        snap.exists = True
        snap.to_dict.return_value = {"game_next_count": count}
        return MonitorService(db)

    def test_returns_limit_minus_used(self):
        from app.models.monitor import get_tier_limits
        limit = get_tier_limits("free", "player")[RequestType.GAME_NEXT]
        svc = self._svc_with_count(3)
        assert svc.remaining_quota("u1", RequestType.GAME_NEXT, user_data={}) == limit - 3

    def test_never_negative_and_does_not_raise(self):
        svc = self._svc_with_count(10_000)
        assert svc.remaining_quota("u1", RequestType.GAME_NEXT, user_data={}) == 0

"""B1: AI 비용 관측 — gemini_cost_krw 헬퍼, log_request is_estimated,
server_budget by_type 롤업 검증."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.models.monitor import (
    GEMINI_INPUT_KRW_PER_TOKEN,
    GEMINI_OUTPUT_KRW_PER_TOKEN,
    RequestType,
    COST_KRW,
    gemini_cost_krw,
)
from app.services.monitor_service import MonitorService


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
             patch("app.services.monitor_service._get_user_tier_from_db",
                   return_value=("user", {})):
            svc.record_usage("u1", RequestType.TTS, actual_cost_krw=3.0)
        add_cost.assert_called_once_with(add_cost.call_args[0][0], 3.0, RequestType.TTS)

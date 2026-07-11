"""B3: 평가 실패가 0점으로 위장되지 않고 eval_status="failed"로 기록되는지 검증."""
import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.errors import AppError
from app.services.content_eval_service import ContentEvalService, EvalFailedError


class TestEvaluateRaises:
    @pytest.mark.asyncio
    async def test_ai_failure_raises_eval_failed_error(self):
        svc = ContentEvalService()
        with patch.object(svc, "_call_vertex_ai", side_effect=RuntimeError("vertex down")):
            with pytest.raises(EvalFailedError):
                await svc.evaluate(characters=[], relationships=[], events=[])

    @pytest.mark.asyncio
    async def test_parse_failure_raises_eval_failed_error(self):
        svc = ContentEvalService()
        with patch.object(svc, "_call_vertex_ai", return_value=("not json at all", 0.5)):
            with pytest.raises(EvalFailedError):
                await svc.evaluate(characters=[], relationships=[], events=[])

    @pytest.mark.asyncio
    async def test_success_returns_scores_and_cost(self):
        svc = ContentEvalService()
        raw = json.dumps({
            "originality": 20, "immersion": 18, "character_appeal": 22,
            "interactivity": 15, "is_adult_content": False, "reason": "good",
        })
        with patch.object(svc, "_call_vertex_ai", return_value=(raw, 1.7)):
            scores, cost = await svc.evaluate(characters=[], relationships=[], events=[])
        assert scores["total"] == 75
        assert cost == 1.7


class TestEvaluateContentFailurePath:
    def _make_service(self):
        from app.services.content_service import ContentService

        db = MagicMock()
        svc = ContentService(db)

        pub_snap = MagicMock()
        pub_snap.exists = True
        pub_snap.to_dict.return_value = {
            "author_uid": "author-1", "max_players": 1, "is_adult": False,
        }
        priv_snap = MagicMock()
        priv_snap.exists = True
        priv_snap.to_dict.return_value = {
            "characters": [{"is_protagonist": True}],
            "initial_relations": [],
            "events": [],
            "eval_detail": {},
        }
        user_snap = MagicMock()
        user_snap.to_dict.return_value = {"subscription": {}, "creator_grade": {}}

        pub_ref = MagicMock()
        pub_ref.get.return_value = pub_snap
        priv_ref = MagicMock()
        priv_ref.get.return_value = priv_snap

        svc._pub_ref = MagicMock(return_value=pub_ref)
        svc._priv_ref = MagicMock(return_value=priv_ref)
        db.collection.return_value.document.return_value.get.return_value = user_snap
        return svc, pub_ref, priv_ref

    @pytest.mark.asyncio
    async def test_failure_writes_status_and_preserves_scores(self):
        svc, pub_ref, priv_ref = self._make_service()

        with patch("app.services.content_eval_service.ContentEvalService.evaluate",
                   new=AsyncMock(side_effect=EvalFailedError("down"))), \
             patch("app.services.monitor_service.MonitorService.log_request") as log_req:
            with pytest.raises(AppError) as exc:
                await svc.evaluate_content("author-1", "content-1")

        assert exc.value.code == "CONTENT_EVAL_FAILED"
        # 실패 상태 기록
        priv_update = priv_ref.update.call_args[0][0]
        assert priv_update["eval_status"] == "failed"
        assert "eval_failed_at" in priv_update
        # 기존 점수(contents_public.eval_score)를 덮어쓰지 않음
        pub_ref.update.assert_not_called()
        # 실패 로그
        assert log_req.call_args.kwargs["success"] is False

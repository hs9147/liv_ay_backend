"""B3: 평가 실패가 0점으로 위장되지 않고 eval_status="failed"로 기록되는지 검증."""
import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.errors import AppError
from app.domains.content.services.content_eval_service import ContentEvalService, EvalFailedError


class TestEvaluateRaises:
    @pytest.mark.asyncio
    async def test_ai_failure_raises_eval_failed_error(self):
        svc = ContentEvalService()
        with patch.object(svc, "_call_vertex_ai", side_effect=RuntimeError("vertex down")):
            with pytest.raises(EvalFailedError):
                await svc.evaluate(overview='', arcs=[], characters=[])

    @pytest.mark.asyncio
    async def test_parse_failure_raises_eval_failed_error(self):
        svc = ContentEvalService()
        with patch.object(svc, "_call_vertex_ai", return_value=("not json at all", 0.5)):
            with pytest.raises(EvalFailedError):
                await svc.evaluate(overview='', arcs=[], characters=[])

    @pytest.mark.asyncio
    async def test_success_returns_scores_and_cost(self):
        svc = ContentEvalService()
        raw = json.dumps({
            "originality": 20, "immersion": 18, "character_appeal": 22,
            "interactivity": 15, "is_adult_content": False, "reason": "good",
        })
        with patch.object(svc, "_call_vertex_ai", return_value=(raw, 1.7)):
            scores, cost = await svc.evaluate(overview='', arcs=[], characters=[])
        assert scores["total"] == 75
        assert cost == 1.7
        # 구모델 응답에 저작권 필드가 없어도 안전한 기본값
        assert scores["copyright_flagged"] is False
        assert scores["copyright_note"] == ""

    @pytest.mark.asyncio
    async def test_copyright_flag_is_parsed(self):
        svc = ContentEvalService()
        raw = json.dumps({
            "originality": 10, "immersion": 10, "character_appeal": 10,
            "interactivity": 10, "is_adult_content": False,
            "copyright_flagged": True,
            "copyright_note": "'해리 포터' 시리즈의 캐릭터·설정과 실질적으로 동일",
            "reason": "ok",
        })
        with patch.object(svc, "_call_vertex_ai", return_value=(raw, 1.0)):
            scores, _ = await svc.evaluate(overview='', arcs=[], characters=[])
        assert scores["copyright_flagged"] is True
        assert "해리 포터" in scores["copyright_note"]


class TestEvaluateContentFailurePath:
    def _make_service(self):
        from app.domains.content.services.content_service import ContentService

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
            "canon": {"status": "ready", "overview": "줄거리"},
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
    async def test_failure_writes_status_and_preserves_scores(self, mocker):
        from app.domains.canon.store import MemoryCanonStore
        mocker.patch("app.domains.canon.store.get_canon_store", return_value=MemoryCanonStore())
        svc, pub_ref, priv_ref = self._make_service()

        with patch("app.domains.content.services.content_eval_service.ContentEvalService.evaluate",
                   new=AsyncMock(side_effect=EvalFailedError("down"))), \
             patch("app.shared.monitor_service.MonitorService.log_request") as log_req:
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


class TestCanonEvaluation:
    @pytest.mark.asyncio
    async def test_prompt_uses_overview_arcs_and_top_characters(self):
        svc = ContentEvalService()
        seen = {}

        async def fake(prompt):
            seen["p"] = prompt
            return json.dumps({"originality": 10, "immersion": 10, "character_appeal": 10,
                               "interactivity": 10, "is_adult_content": False, "reason": "ok"}), 0.1
        chars = [{"name": f"인물{i}", "appearances": i, "first_chapter": 1, "last_chapter": 2} for i in range(40)]
        with patch.object(svc, "_call_vertex_ai", side_effect=fake):
            await svc.evaluate(overview="도원결의부터", arcs=[{"arc_no": 1, "chapter_from": 1, "chapter_to": 10,
                                                              "summary": "황건적의 난"}], characters=chars)
        assert "도원결의부터" in seen["p"] and "[1-10] 황건적의 난" in seen["p"]
        assert "인물39" in seen["p"] and "인물5 " not in seen["p"]   # 비중 상위 30명만

    @pytest.mark.asyncio
    async def test_unbuilt_library_cannot_be_evaluated(self):
        svc, _, priv_ref = TestEvaluateContentFailurePath()._make_service()
        priv_ref.get.return_value.to_dict.return_value = {"canon": {"status": "building"}}
        with pytest.raises(AppError) as exc:
            await svc.evaluate_content("author-1", "content-1")
        assert exc.value.code == "CANON_NOT_READY"

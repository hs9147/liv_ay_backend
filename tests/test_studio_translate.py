"""번역 초벌 (I3) — 빈 필드만 채움(오버라이드 보존), 선차감·환불."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.translate_service import (
    STUDIO_TRANSLATE_GEM_COST,
    StudioTranslateService,
    collect_missing,
)
from tests.test_studio_node_service import PID, UID, FakeDB

NOW = datetime.now(timezone.utc)
NODES = [
    {"node_id": "nd_s", "type": "story", "parent_id": None, "order": 1,
     "title_i18n": {"ko": "제목", "en": "Manual Title"},  # en은 수동 오버라이드 — 보존 대상
     "synopsis_i18n": {"ko": "시놉시스입니다"}, "updated_at": NOW},
    {"node_id": "nd_sc", "type": "scene", "parent_id": "nd_s", "order": 1,
     "text_i18n": {"ko": "씬 본문"}, "updated_at": NOW},
    {"node_id": "nd_other", "type": "scene", "parent_id": "nd_s2", "order": 1,
     "text_i18n": {"ko": "다른 스토리"}, "updated_at": NOW},
]


def test_collect_missing_skips_overrides_and_other_stories():
    missing = collect_missing(NODES, "nd_s", "ko", "en")
    assert "nd_s::title_i18n" not in missing          # 수동 오버라이드 보존
    assert missing["nd_s::synopsis_i18n"] == "시놉시스입니다"
    assert missing["nd_sc::text_i18n"] == "씬 본문"
    assert "nd_other::text_i18n" not in missing       # 타 스토리 제외


def _make_db():
    db = FakeDB()
    db.collection("studio_projects").document(PID).set(
        {"project_id": PID, "owner_uid": UID, "primary_locale": "ko",
         "node_count": {}, "updated_at": NOW})
    nodes_coll = db.collection("studio_projects").document(PID).collection("nodes")
    for n in NODES[:2]:
        nodes_coll.document(n["node_id"]).set(n)
    return db


@pytest.mark.asyncio
async def test_translate_fills_only_missing_and_charges():
    db = _make_db()
    svc = StudioTranslateService(db)
    credit = MagicMock()
    credit.apply_gem.return_value = {"balance_after": 5}
    vertex = MagicMock()
    vertex.generate_summary = AsyncMock(return_value=(
        '{"nd_s::synopsis_i18n": "A synopsis", "nd_sc::text_i18n": "Scene body"}', 0.1))

    with patch("app.shared.credit_engine.CreditEngine", return_value=credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", return_value=vertex):
        result = await svc.translate_story(UID, PID, "nd_s", ["en"])

    assert result["translated"] == {"en": 2}
    assert credit.apply_gem.call_args.kwargs["amount"] == -STUDIO_TRANSLATE_GEM_COST
    story = db.collection("studio_projects").document(PID).collection("nodes") \
              .document("nd_s").get().to_dict()
    assert story["synopsis_i18n"]["en"] == "A synopsis"
    assert story["title_i18n"]["en"] == "Manual Title"  # 오버라이드 유지


@pytest.mark.asyncio
async def test_translate_failure_refunds():
    db = _make_db()
    svc = StudioTranslateService(db)
    credit = MagicMock()
    credit.apply_gem.return_value = {"balance_after": 5}
    vertex = MagicMock()
    vertex.generate_summary = AsyncMock(side_effect=RuntimeError("provider down"))

    with patch("app.shared.credit_engine.CreditEngine", return_value=credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", return_value=vertex), \
         patch("app.shared.credit_guard.refund_credit") as refund:
        with pytest.raises(AppError) as e:
            await svc.translate_story(UID, PID, "nd_s", ["en", "ja"])

    assert e.value.code == "STUDIO_TRANSLATE_FAILED"
    refund.assert_called_once()
    assert refund.call_args.args[2] == STUDIO_TRANSLATE_GEM_COST * 2

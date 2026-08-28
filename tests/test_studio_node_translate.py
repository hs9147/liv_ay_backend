"""StudioNodeTranslate — 작업물 translations 레이어(E3). Vertex·credit mock."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.node_translate_service import (
    StudioNodeTranslateService,
    collect_missing,
)
from app.models.studio import StudioGraphNodeCreateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"


# ── collect_missing (순수) ───────────────────────────────────

def test_collect_missing_skips_existing():
    nodes = [
        {"node_id": "c1", "type": "character", "static": {"name": "리나", "intro": "기사"}},
        {"node_id": "e1", "type": "event", "name": "결전", "description": ""},
    ]
    existing = {"c1": {"name": "Rina"}}  # name 이미 번역됨
    missing = collect_missing(nodes, existing)
    assert missing == {"c1::intro": "기사", "e1::name": "결전"}  # 빈/기존 제외


# ── 서비스 번역 ──────────────────────────────────────────────

@pytest.fixture
def svc():
    db = FakeDB()
    db.collection("users").document(UID).set({"subscription": {"plan": "pro"}})
    return StudioNodeTranslateService(db, FakeSupabase())


def _seed_work(g):
    c1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="character",
                                                         data={"static": {"name": "리나", "intro": "기사"}}))
    ev = g.create_node(UID, StudioGraphNodeCreateRequest(type="event",
                                                         data={"name": "결전", "description": "최후의 전투"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛",
        "refs": [{"node_id": c1["node_id"]}, {"node_id": ev["node_id"]}]}))
    return work, c1["node_id"], ev["node_id"]


def test_translate_writes_translations_layer(svc):
    work, c1, ev = _seed_work(svc.graph)

    async def _fake_summary(prompt, **kwargs):
        # 프롬프트 안의 배치 JSON을 파싱해 값 앞에 EN: 붙여 반환
        body = prompt[prompt.find("{"):]
        batch = json.loads(body)
        return json.dumps({k: f"EN:{v}" for k, v in batch.items()}, ensure_ascii=False), 0

    credit = MagicMock()
    credit.return_value.apply_gem = MagicMock(return_value={"balance_after": 90})
    vertex = MagicMock()
    vertex.return_value.generate_summary = AsyncMock(side_effect=_fake_summary)

    with patch("app.shared.credit_engine.CreditEngine", credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", vertex), \
         patch("app.shared.credit_guard.refund_credit") as refund:
        out = asyncio.run(svc.translate_work(UID, work["node_id"], ["en"]))

    assert out["translated"]["en"] == 4  # name/intro + name/description
    refund.assert_not_called()
    # 본문은 Supabase, Firestore에는 색인만 (007)
    node = svc.graph.get_node(UID, work["node_id"])
    assert node["translations_locales"] == ["en"]
    assert "translations" not in node
    tr = svc.graph.work_translation(UID, work["node_id"], "en")
    assert tr[c1] == {"name": "EN:리나", "intro": "EN:기사"}
    assert tr[ev] == {"name": "EN:결전", "description": "EN:최후의 전투"}
    # 소스 노드는 단일 언어 불변 (K5)
    assert "translations" not in svc.graph.get_node(UID, c1)


def test_translate_prompt_includes_glossary_terms(svc):
    """E8 용어집이 번역 프롬프트의 용어 기준으로 주입된다 (v3.0 §2.5)."""
    g = svc.graph
    world = g.create_node(UID, StudioGraphNodeCreateRequest(type="world", data={
        "glossary": [{"id": "gl_1", "term": "에테르", "definition": "마력의 근원"}]}))
    ev = g.create_node(UID, StudioGraphNodeCreateRequest(type="event", data={"name": "결전"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛",
        "refs": [{"node_id": world["node_id"]}, {"node_id": ev["node_id"]}]}))

    prompts: list[str] = []

    async def _capture(prompt, **kwargs):
        prompts.append(prompt)
        body = prompt[prompt.find("{"):]
        return json.dumps({k: f"EN:{v}" for k, v in json.loads(body).items()},
                          ensure_ascii=False), 0

    credit = MagicMock()
    credit.return_value.apply_gem = MagicMock(return_value={"balance_after": 90})
    vertex = MagicMock()
    vertex.return_value.generate_summary = AsyncMock(side_effect=_capture)

    with patch("app.shared.credit_engine.CreditEngine", credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", vertex), \
         patch("app.shared.credit_guard.refund_credit"):
        asyncio.run(svc.translate_work(UID, work["node_id"], ["en"]))

    assert prompts and all("에테르: 마력의 근원" in p for p in prompts)


def test_translate_refunds_on_failure(svc):
    work, _, _ = _seed_work(svc.graph)
    credit = MagicMock()
    credit.return_value.apply_gem = MagicMock(return_value={"balance_after": 90})
    vertex = MagicMock()
    vertex.return_value.generate_summary = AsyncMock(side_effect=RuntimeError("vertex down"))

    with patch("app.shared.credit_engine.CreditEngine", credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", vertex), \
         patch("app.shared.credit_guard.refund_credit") as refund:
        with pytest.raises(AppError) as e:
            asyncio.run(svc.translate_work(UID, work["node_id"], ["en", "ja"]))
    assert e.value.code == "STUDIO_TRANSLATE_FAILED"
    refund.assert_called_once()


def test_translate_rejects_non_work(svc):
    ch = svc.graph.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "x"}}))
    with pytest.raises(AppError) as e:
        asyncio.run(svc.translate_work(UID, ch["node_id"], ["en"]))
    assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"


def test_translate_refunds_when_store_fails(svc):
    """저장이 실패해도 환불이 돈다.

    예전에는 최종 쓰기가 try 밖에 있어서, Firestore가 1MiB로 문서를 거부하면
    보석은 빠지고 번역은 없는데 환불도 돌지 않았다.
    """
    work, _, _ = _seed_work(svc.graph)

    async def _fake_summary(prompt, **kwargs):
        body = prompt[prompt.find("{"):]
        return json.dumps({k: f"EN:{v}" for k, v in json.loads(body).items()},
                          ensure_ascii=False), 0

    credit = MagicMock()
    credit.return_value.apply_gem = MagicMock(return_value={"balance_after": 90})
    vertex = MagicMock()
    vertex.return_value.generate_summary = AsyncMock(side_effect=_fake_summary)

    with patch("app.shared.credit_engine.CreditEngine", credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", vertex), \
         patch("app.shared.credit_guard.refund_credit") as refund, \
         patch.object(svc.graph, "write_work_translation",
                      side_effect=RuntimeError("payload too large")):
        with pytest.raises(AppError):
            asyncio.run(svc.translate_work(UID, work["node_id"], ["en"]))

    refund.assert_called_once()


def test_translate_moves_other_legacy_locales(svc):
    """옛 자리에 있던 **다른** locale도 함께 옮긴다 — 지우면서 잃지 않는다."""
    work, c1, _ = _seed_work(svc.graph)
    svc.graph._ref(work["node_id"]).update(
        {"translations": {"ja": {c1: {"name": "リナ"}}}})

    async def _fake_summary(prompt, **kwargs):
        body = prompt[prompt.find("{"):]
        return json.dumps({k: f"EN:{v}" for k, v in json.loads(body).items()},
                          ensure_ascii=False), 0

    credit = MagicMock()
    credit.return_value.apply_gem = MagicMock(return_value={"balance_after": 90})
    vertex = MagicMock()
    vertex.return_value.generate_summary = AsyncMock(side_effect=_fake_summary)

    with patch("app.shared.credit_engine.CreditEngine", credit), \
         patch("app.shared.vertex_ai_service.VertexAIService", vertex), \
         patch("app.shared.credit_guard.refund_credit"):
        asyncio.run(svc.translate_work(UID, work["node_id"], ["en"]))

    node = svc.graph.get_node(UID, work["node_id"])
    assert node["translations_locales"] == ["en", "ja"]
    assert "translations" not in node
    assert svc.graph.work_translation(UID, work["node_id"], "ja") == {c1: {"name": "リナ"}}

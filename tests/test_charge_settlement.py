"""코인 차감을 AI 호출과 겹쳐 돌리고 씬 저장 직전에 확정하는 계약.

AI 호출이 차감보다 항상 오래 걸리므로, 차감 결과를 기다리지 않고 시작해 두었다가
생성이 끝난 뒤 확정한다. 확정 지점이 '씬을 저장하기 전'이어야 하는 이유는
차감이 실패한 턴의 씬이 세션에 남아 무료로 노출되는 것을 막기 위해서다.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.game.services.game_service import GameService
from app.shared.state_memory import StateMemory


def _service() -> GameService:
    """협력자를 전부 대역으로 채운 GameService (생성자 우회)."""
    svc = GameService.__new__(GameService)
    svc.db = MagicMock()
    svc.state_memory = StateMemory()
    svc.context_builder = MagicMock()
    svc.context_builder.build_game_prompt.return_value = ("sys", "usr")
    svc.context_builder._resolve_active_characters.return_value = []
    svc.ai_service = MagicMock()
    svc.ai_service.generate_scene = AsyncMock(
        return_value=({"situation": "s", "dialogue": [], "choices": []}, 0.0),
    )
    svc.temp_char = MagicMock()
    svc.temp_char.resolve_scene_characters.side_effect = lambda scene_data, **_: scene_data
    svc.rag_service = MagicMock()
    svc.rag_service.fetch_scene_chunks = AsyncMock(return_value=[])
    return svc


async def _generate(svc: GameService, settle_charge):
    return await svc._generate_scene(
        session_id="s1",
        content_id="c1",
        pub_data={},
        priv_data={"characters": [], "background": {}, "events": [], "scenes": [], "context": ""},
        layer2_state={"turn_count": 1, "world_state": {"active_event_ids": []}},
        choice_text="가자",
        settle_charge=settle_charge,
    )


@pytest.mark.asyncio
async def test_failed_charge_prevents_scene_from_being_saved():
    """차감이 실패하면 씬을 저장하지 않고 예외를 전파한다 — 무료 씬 방지."""
    svc = _service()

    async def settle():
        raise AppError("INSUFFICIENT_COIN_BALANCE")

    with pytest.raises(AppError, match="INSUFFICIENT_COIN_BALANCE"):
        await _generate(svc, settle)

    svc.db.collection.return_value.document.return_value.update.assert_not_called()


@pytest.mark.asyncio
async def test_charge_is_settled_only_after_the_ai_call():
    """차감 확정이 AI 호출보다 뒤여야 둘이 겹쳐 돈다 (앞서면 직렬화된다)."""
    svc = _service()
    order: list[str] = []

    async def _ai(*_a, **_kw):
        order.append("ai")
        return {"situation": "s", "dialogue": [], "choices": []}, 0.0

    async def settle():
        order.append("settle")
        return {"tx_id": "t"}, 3

    svc.ai_service.generate_scene = _ai
    await _generate(svc, settle)

    assert order == ["ai", "settle"]


@pytest.mark.asyncio
async def test_successful_charge_lets_the_scene_be_saved():
    svc = _service()

    async def settle():
        return {"tx_id": "t"}, 3

    await _generate(svc, settle)

    update = svc.db.collection.return_value.document.return_value.update
    update.assert_called_once()
    assert "current_scene" in update.call_args.args[0]


@pytest.mark.asyncio
async def test_charge_runs_concurrently_with_generation():
    """차감이 AI보다 먼저 시작되어 겹쳐 도는지 — 확정 시점엔 이미 끝나 있어야 한다."""
    svc = _service()
    charge_done = asyncio.Event()

    async def _charge():
        await asyncio.sleep(0)  # 차감은 AI보다 짧다
        charge_done.set()
        return {"tx_id": "t"}, 3

    task = asyncio.create_task(_charge())

    async def _ai(*_a, **_kw):
        await asyncio.sleep(0.01)  # AI가 더 오래 걸리는 동안 차감이 끝난다
        return {"situation": "s", "dialogue": [], "choices": []}, 0.0

    async def settle():
        assert charge_done.is_set(), "AI가 끝난 시점엔 차감이 이미 완료돼 있어야 한다"
        return await task

    svc.ai_service.generate_scene = _ai
    await _generate(svc, settle)

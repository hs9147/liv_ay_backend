"""동적 세션 사건: 자유플레이 고갈 시에만 생성, 콘텐츠 문서 불변 검증."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.domains.game.services.game_service import GameService


def _service() -> GameService:
    return GameService(db=MagicMock())


def _session(free_play=True, max_players=1):
    return {
        "synopsis": "테스트 시놉시스",
        "current_scene": {"outcome_description": "막다른 길"},
        "game_language": "ko",
        "max_players": max_players,
    }


@pytest.mark.asyncio
async def test_generates_when_exhausted_in_free_play():
    svc = _service()
    priv_data = {"synopsis": "s", "characters": [], "events": [{"event_id": "ev1", "name": "원래사건"}]}
    layer2 = {"free_play": True, "world_state": {"active_event_ids": [], "possible_event_ids": []}}

    with patch.object(svc, "_ai_generate_session_event",
                      new=AsyncMock(return_value=({"name": "새 사건", "description": "설명"}, 1.5))):
        cost = await svc._maybe_generate_session_event(layer2, priv_data, _session())

    assert cost == 1.5
    # 세션에만 추가
    assert len(layer2["session_events"]) == 1
    assert layer2["session_events"][0]["event_id"] == "sess_ev_1"
    # 활성화됨
    assert "sess_ev_1" in layer2["world_state"]["active_event_ids"]
    assert layer2["world_state"]["events"]["sess_ev_1"]["stage"] == 1.0
    # 병합된 priv_data(메모리)에는 반영되되, 원본 콘텐츠 사건 리스트는 그대로
    assert len(priv_data["events"]) == 2


@pytest.mark.asyncio
async def test_skips_when_events_still_available():
    svc = _service()
    priv_data = {"characters": [], "events": []}
    layer2 = {"free_play": True, "world_state": {"active_event_ids": ["ev1"], "possible_event_ids": []}}

    ai = AsyncMock()
    with patch.object(svc, "_ai_generate_session_event", new=ai):
        cost = await svc._maybe_generate_session_event(layer2, priv_data, _session())

    assert cost == 0.0
    ai.assert_not_called()
    assert "session_events" not in layer2 or layer2.get("session_events") == []


@pytest.mark.asyncio
async def test_no_cap_keeps_generating():
    svc = _service()
    priv_data = {"characters": [], "events": []}
    layer2 = {
        "free_play": True,
        "world_state": {"active_event_ids": [], "possible_event_ids": []},
        "session_events": [{"event_id": f"sess_ev_{i}"} for i in range(1, 11)],  # 이미 10개
    }

    with patch.object(svc, "_ai_generate_session_event",
                      new=AsyncMock(return_value=({"name": "11번째", "description": "설명"}, 1.0))):
        cost = await svc._maybe_generate_session_event(layer2, priv_data, _session())

    # 개수 한도 없음 — 계속 생성
    assert cost == 1.0
    assert len(layer2["session_events"]) == 11
    assert layer2["session_events"][10]["event_id"] == "sess_ev_11"


@pytest.mark.asyncio
async def test_holds_when_not_plausible():
    """개연성·당위성 부족(AI가 None 반환) 시 사건 미생성, 비용만 반영."""
    svc = _service()
    priv_data = {"characters": [], "events": []}
    layer2 = {"free_play": True, "world_state": {"active_event_ids": [], "possible_event_ids": []}}

    with patch.object(svc, "_ai_generate_session_event",
                      new=AsyncMock(return_value=(None, 0.8))):
        cost = await svc._maybe_generate_session_event(layer2, priv_data, _session())

    assert cost == 0.8                       # 판단 비용은 반영
    assert layer2.get("session_events") == []  # 사건 미생성
    assert layer2["world_state"]["active_event_ids"] == []


@pytest.mark.asyncio
async def test_ai_failure_is_swallowed():
    svc = _service()
    priv_data = {"characters": [], "events": []}
    layer2 = {"free_play": True, "world_state": {"active_event_ids": [], "possible_event_ids": []}}

    with patch.object(svc, "_ai_generate_session_event",
                      new=AsyncMock(side_effect=RuntimeError("vertex down"))):
        cost = await svc._maybe_generate_session_event(layer2, priv_data, _session())

    assert cost == 0.0
    assert layer2.get("session_events") == []
    assert layer2["world_state"]["active_event_ids"] == []

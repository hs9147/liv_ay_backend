"""
GameService 통합 테스트 — next_scene 코인 롤백 경로
- CreditEngine / MonitorService / VertexAIService는 모두 Mock으로 격리
- AI 실패 시 코인 환불 로직 및 session status=error 갱신 검증
"""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.game import GameNextRequest, SceneStatus
from app.models.transaction import TransactionType
from app.services.game_service import GameService, CUSTOM_TEXT_COIN_COST


# ── 픽스처 ────────────────────────────────────────────────────

@pytest.fixture
def game_service(mock_db):
    """
    GameService 인스턴스 — 외부 의존성(AI, Firestore)은 모두 Mock으로 교체
    VertexAIService / ContextBuilder / TempCharService는 __init__ 에서
    인스턴스화되므로 생성 후 즉시 교체
    """
    service = GameService(mock_db)
    service.credit = MagicMock()
    service.monitor = MagicMock()
    service.context_builder = MagicMock()
    service.ai_service = MagicMock()
    service.temp_char = MagicMock()
    return service


def _session_data(
    session_id: str = "sess-1",
    choices: list | None = None,
    turn_count: int = 0,
) -> dict:
    return {
        "session_id": session_id,
        "layer2_state": {
            "turn_count": turn_count,
            "choices_history": [],
            "temp_char_cache": {},
        },
        "current_scene": {
            "choices": choices or [],
        },
    }


def _patch_session(mocker, service: GameService, session_data: dict) -> MagicMock:
    session_ref = MagicMock()
    session_ref.get.return_value.to_dict.return_value = session_data
    mocker.patch.object(service, "_session_ref", return_value=session_ref)
    return session_ref


def _patch_content(mocker, service: GameService) -> None:
    mocker.patch.object(
        service,
        "_load_content",
        return_value=(
            {"is_hidden": False, "is_adult": False},
            {"context": "", "characters": [], "background": {}},
        ),
    )


def _ai_success_scene() -> dict:
    return {
        "situation": "test situation",
        "choices": [],
        "dialogue": [],
        "ai_understood": "player acted",
        "characters_on_scene": [],
    }


# ── 테스트 ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_next_scene_custom_text_coin_deducted(mocker, game_service):
    """직접 입력 선택지(is_custom=True) → spend_coin 호출됨"""
    choices = [{"id": 0, "text": "직접입력", "is_custom": True}]
    _patch_session(mocker, game_service, _session_data(choices=choices))
    _patch_content(mocker, game_service)

    scene_result = _ai_success_scene()
    mocker.patch.object(game_service, "_generate_scene", new=AsyncMock(return_value=scene_result))
    game_service.credit.spend_coin.return_value = {"tx_id": "tx-1", "balance_after": 90}

    mocker.patch.object(game_service, "_should_show_rating", return_value=False)
    mocker.patch.object(game_service, "_get_coin_balance", return_value=90)

    req = GameNextRequest(
        session_id="sess-1",
        content_id="content-1",
        choice_id=0,
        custom_text="나는 앞으로 간다",
    )
    result = await game_service.next_scene("uid1", req)

    game_service.credit.spend_coin.assert_called_once_with(
        uid="uid1",
        amount=CUSTOM_TEXT_COIN_COST,
        tx_type=TransactionType.CUSTOM_TEXT,
        content_id="content-1",
    )
    assert result["coin_spent"] == CUSTOM_TEXT_COIN_COST


@pytest.mark.asyncio
async def test_next_scene_insufficient_coin_raises(mocker, game_service):
    """코인 부족(spend_coin ValueError) → ValueError 재발생, session 상태 미변경"""
    choices = [{"id": 0, "text": "직접입력", "is_custom": True}]
    session_ref = _patch_session(mocker, game_service, _session_data(choices=choices))
    _patch_content(mocker, game_service)

    game_service.credit.spend_coin.side_effect = ValueError("Insufficient coin balance")

    req = GameNextRequest(
        session_id="sess-1",
        content_id="content-1",
        choice_id=0,
        custom_text="나는 앞으로 간다",
    )
    with pytest.raises(ValueError, match="Insufficient coin balance"):
        await game_service.next_scene("uid1", req)

    # 코인 차감 실패 시 session processing 상태로 진입하지 않음
    session_ref.update.assert_not_called()


@pytest.mark.asyncio
async def test_next_scene_ai_failure_triggers_rollback(mocker, game_service):
    """AI 실패 → refund_coin 호출 + session status=error"""
    choices = [{"id": 0, "text": "직접입력", "is_custom": True}]
    session_ref = _patch_session(mocker, game_service, _session_data(choices=choices))
    _patch_content(mocker, game_service)

    game_service.credit.spend_coin.return_value = {"tx_id": "tx-1", "balance_after": 90}
    mocker.patch.object(
        game_service, "_generate_scene",
        new=AsyncMock(side_effect=RuntimeError("Vertex AI error"))
    )

    req = GameNextRequest(
        session_id="sess-1",
        content_id="content-1",
        choice_id=0,
        custom_text="나는 앞으로 간다",
    )
    with pytest.raises(RuntimeError, match="Vertex AI error"):
        await game_service.next_scene("uid1", req)

    # 코인 환불 호출 검증
    game_service.credit.refund_coin.assert_called_once_with(
        uid="uid1",
        amount=CUSTOM_TEXT_COIN_COST,
        tx_type=TransactionType.CUSTOM_TEXT_REFUND,
        content_id="content-1",
    )

    # session status=error 기록 검증 (마지막 update 호출)
    last_update = session_ref.update.call_args_list[-1][0][0]
    assert last_update["current_scene"]["status"] == SceneStatus.ERROR.value


@pytest.mark.asyncio
async def test_next_scene_rollback_failure_logged(mocker, game_service, caplog):
    """AI + refund_coin 모두 실패 → 원래 예외 재발생, 에러 로그 기록"""
    choices = [{"id": 0, "text": "직접입력", "is_custom": True}]
    _patch_session(mocker, game_service, _session_data(choices=choices))
    _patch_content(mocker, game_service)

    game_service.credit.spend_coin.return_value = {"tx_id": "tx-1", "balance_after": 90}
    mocker.patch.object(
        game_service, "_generate_scene",
        new=AsyncMock(side_effect=RuntimeError("Vertex AI error"))
    )
    game_service.credit.refund_coin.side_effect = ValueError("Firestore refund failed")

    req = GameNextRequest(
        session_id="sess-1",
        content_id="content-1",
        choice_id=0,
        custom_text="나는 앞으로 간다",
    )

    with caplog.at_level(logging.ERROR, logger="app.services.game_service"):
        with pytest.raises(RuntimeError, match="Vertex AI error"):
            await game_service.next_scene("uid1", req)

    assert "Coin rollback failed" in caplog.text


@pytest.mark.asyncio
async def test_next_scene_choice_no_coin_deducted(mocker, game_service):
    """일반 선택지(is_custom=False) → spend_coin 미호출, coin_spent=0"""
    choices = [{"id": 1, "text": "공격한다", "is_custom": False}]
    _patch_session(mocker, game_service, _session_data(choices=choices))
    _patch_content(mocker, game_service)

    scene_result = _ai_success_scene()
    mocker.patch.object(game_service, "_generate_scene", new=AsyncMock(return_value=scene_result))

    mocker.patch.object(game_service, "_should_show_rating", return_value=False)
    mocker.patch.object(game_service, "_get_coin_balance", return_value=100)

    req = GameNextRequest(
        session_id="sess-1",
        content_id="content-1",
        choice_id=1,
    )
    result = await game_service.next_scene("uid1", req)

    game_service.credit.spend_coin.assert_not_called()
    assert result["coin_spent"] == 0

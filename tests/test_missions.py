"""플레이 미션(일일 사용 미션) — 진행도 누적/보상 지급/목록 조회 검증."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import AppError
from app.shared.credit_engine import CreditEngine, _today_str, PLAY_MISSION_TARGET_TURNS


def _engine_with_user(user_data: dict) -> CreditEngine:
    db = MagicMock()
    snapshot = MagicMock()
    snapshot.exists = True
    snapshot.to_dict.return_value = user_data
    db.collection.return_value.document.return_value.get.return_value = snapshot
    return CreditEngine(db)


# ── record_play_turn ─────────────────────────────────────────


def test_record_play_turn_increments_same_day():
    engine = _engine_with_user({"daily_status": {"play_date": _today_str(), "play_turns": 2}})
    engine.record_play_turn("u1")
    update = engine.db.collection.return_value.document.return_value.update
    update.assert_called_once()
    assert list(update.call_args.args[0].keys()) == ["daily_status.play_turns"]


def test_record_play_turn_resets_on_new_day():
    engine = _engine_with_user({"daily_status": {"play_date": "2000-01-01", "play_turns": 9}})
    engine.record_play_turn("u1")
    update = engine.db.collection.return_value.document.return_value.update
    update.assert_called_once_with({
        "daily_status.play_date": _today_str(),
        "daily_status.play_turns": 1,
    })


def test_record_play_turn_swallows_errors():
    engine = CreditEngine(MagicMock())
    engine.db.collection.side_effect = RuntimeError("firestore down")
    engine.record_play_turn("u1")  # 예외가 전파되면 실패


# ── grant_play_mission_coin ──────────────────────────────────


def _grant(daily_status: dict, coin: int = 0):
    engine = _engine_with_user({"daily_status": daily_status, "credits": {"coin": coin}})
    # 트랜잭션 내부 read도 같은 mock user_ref.get을 쓰도록 맞춰져 있다
    return engine.grant_play_mission_coin("u1")


def test_grant_play_mission_success():
    result = _grant(
        {"play_date": _today_str(), "play_turns": PLAY_MISSION_TARGET_TURNS}, coin=5,
    )
    assert result["amount"] == 10
    assert result["balance_after"] == 15
    assert result["type"] == "play_mission"


def test_grant_play_mission_not_completed():
    with pytest.raises(AppError, match="PLAY_MISSION_NOT_COMPLETED"):
        _grant({"play_date": _today_str(), "play_turns": PLAY_MISSION_TARGET_TURNS - 1})


def test_grant_play_mission_stale_progress_counts_as_zero():
    with pytest.raises(AppError, match="PLAY_MISSION_NOT_COMPLETED"):
        _grant({"play_date": "2000-01-01", "play_turns": 99})


def test_grant_play_mission_already_claimed():
    with pytest.raises(AppError, match="PLAY_MISSION_ALREADY_CLAIMED"):
        _grant({
            "play_date": _today_str(),
            "play_turns": PLAY_MISSION_TARGET_TURNS,
            "last_play_mission_date": _today_str(),
        })


# ── GET /auth/missions ───────────────────────────────────────


@pytest.mark.asyncio
async def test_missions_composition():
    from app.domains.trust.routes.auth import get_missions

    user_data = {
        "daily_status": {
            "last_daily_coin": datetime.now(timezone.utc),  # 오늘 출석 완료
            "play_date": _today_str(),
            "play_turns": 3,
            "last_ad_watch_date": "2000-01-01",  # 광고는 어제 기록 → 오늘 0회
            "ad_watch_count": 3,
        },
        "reward_flags": {"first_content_posted": True, "has_achieved_90_score": False},
        "is_reward_eligible": True,
    }
    snapshot = MagicMock()
    snapshot.to_dict.return_value = user_data
    db = MagicMock()
    db.collection.return_value.document.return_value.get.return_value = snapshot

    with patch("app.domains.trust.routes.auth.get_db", return_value=db):
        res = await get_missions(current_user=MagicMock(uid="u1"))

    daily = {m["id"]: m for m in res["daily"]}
    assert daily["attendance"]["claimed"] is True
    assert daily["attendance"]["reward_coin"] == 20  # 무료 계정
    assert daily["play_turns"]["progress"] == 3
    assert daily["play_turns"]["target"] == PLAY_MISSION_TARGET_TURNS
    assert daily["play_turns"]["claimed"] is False
    assert daily["ad_watch"]["progress"] == 0  # 날짜가 지나면 리셋

    ach = {m["id"]: m for m in res["achievement"]}
    assert ach["first_content"]["claimed"] is True
    assert ach["viral_90"]["claimed"] is False
    assert ach["phone_verify"]["reward_gem"] == 5
    assert res["is_reward_eligible"] is True


@pytest.mark.asyncio
async def test_missions_pro_attendance_reward():
    from app.domains.trust.routes.auth import get_missions

    snapshot = MagicMock()
    snapshot.to_dict.return_value = {"subscription": {"plan": "pro"}}
    db = MagicMock()
    db.collection.return_value.document.return_value.get.return_value = snapshot

    with patch("app.domains.trust.routes.auth.get_db", return_value=db):
        res = await get_missions(current_user=MagicMock(uid="u1"))

    daily = {m["id"]: m for m in res["daily"]}
    assert daily["attendance"]["reward_coin"] == 150
    assert daily["attendance"]["claimed"] is False

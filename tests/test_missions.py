"""미션 체계 — 일일 플레이/튜토리얼 진행 기록, 보상 지급, 목록 조회, 카탈로그 정합성."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import AppError
from app.shared.credit_engine import CreditEngine, _today_str, PLAY_MISSION_TARGET_TURNS
from app.shared.mission_catalog import load_catalog, tutorial_mission


def _engine_with_user(user_data: dict) -> CreditEngine:
    db = MagicMock()
    snapshot = MagicMock()
    snapshot.exists = True
    snapshot.to_dict.return_value = user_data
    db.collection.return_value.document.return_value.get.return_value = snapshot
    return CreditEngine(db)


# ── record_play_turn ─────────────────────────────────────────


def test_record_play_turn_increments_same_day():
    engine = _engine_with_user({
        "daily_status": {"play_date": _today_str(), "play_turns": 2},
        "tutorial_status": {"first_single_play": True},
    })
    engine.record_play_turn("u1")
    update = engine.db.collection.return_value.document.return_value.update
    update.assert_called_once()
    assert list(update.call_args.args[0].keys()) == ["daily_status.play_turns"]


def test_record_play_turn_resets_on_new_day():
    engine = _engine_with_user({
        "daily_status": {"play_date": "2000-01-01", "play_turns": 9},
        "tutorial_status": {"first_single_play": True},
    })
    engine.record_play_turn("u1")
    update = engine.db.collection.return_value.document.return_value.update
    update.assert_called_once_with({
        "daily_status.play_date": _today_str(),
        "daily_status.play_turns": 1,
    })


def test_record_play_turn_marks_tutorial_by_mode():
    engine = _engine_with_user({"daily_status": {}})
    engine.record_play_turn("u1", mode="multi")
    update = engine.db.collection.return_value.document.return_value.update
    assert update.call_args.args[0]["tutorial_status.first_multi_play"] is True

    engine2 = _engine_with_user({"daily_status": {}})
    engine2.record_play_turn("u1")  # 기본 single
    update2 = engine2.db.collection.return_value.document.return_value.update
    assert update2.call_args.args[0]["tutorial_status.first_single_play"] is True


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


# ── record_tutorial_step / grant_tutorial_reward ─────────────


def test_record_tutorial_step_writes_once():
    engine = _engine_with_user({"tutorial_status": {}})
    engine.record_tutorial_step("u1", "first_image_gen")
    update = engine.db.collection.return_value.document.return_value.update
    update.assert_called_once_with({"tutorial_status.first_image_gen": True})


def test_record_tutorial_step_noop_if_done():
    engine = _engine_with_user({"tutorial_status": {"first_image_gen": True}})
    engine.record_tutorial_step("u1", "first_image_gen")
    engine.db.collection.return_value.document.return_value.update.assert_not_called()


def _grant_tutorial(user_data: dict, mission_id="first_single_play", currency="coin", amount=20):
    engine = _engine_with_user(user_data)
    return engine.grant_tutorial_reward("u1", mission_id, currency=currency, amount=amount)


def test_grant_tutorial_success_coin():
    result = _grant_tutorial({
        "is_reward_eligible": True,
        "tutorial_status": {"first_single_play": True},
        "credits": {"coin": 5},
    })
    assert result["amount"] == 20
    assert result["balance_after"] == 25
    assert result["mission_id"] == "first_single_play"
    assert result["expires_at"] is None  # 튜토리얼 보상은 영구


def test_grant_tutorial_success_gem():
    result = _grant_tutorial(
        {
            "is_reward_eligible": True,
            "tutorial_status": {"first_image_gen": True},
            "credits": {"gem": 3},
        },
        mission_id="first_image_gen", currency="gem", amount=1,
    )
    assert result["currency"] == "gem"
    assert result["balance_after"] == 4


def test_grant_tutorial_not_completed():
    with pytest.raises(AppError, match="TUTORIAL_MISSION_NOT_COMPLETED"):
        _grant_tutorial({"is_reward_eligible": True, "tutorial_status": {}})


def test_grant_tutorial_already_claimed():
    with pytest.raises(AppError, match="TUTORIAL_MISSION_ALREADY_CLAIMED"):
        _grant_tutorial({
            "is_reward_eligible": True,
            "tutorial_status": {"first_single_play": True, "first_single_play_claimed": True},
        })


def test_grant_tutorial_requires_eligibility():
    with pytest.raises(AppError, match="NOT_ELIGIBLE_FIRST_ACCOUNT_REWARD"):
        _grant_tutorial({
            "is_reward_eligible": False,
            "tutorial_status": {"first_single_play": True},
        })


# ── 카탈로그 정합성 — JSON이 표시하는 값과 실제 지급 상수의 불일치 방지 ──


def test_catalog_matches_credit_engine_constants():
    from app.models.transaction import TransactionType
    from app.shared.credit_engine import (
        REWARD_COINS, PRO_DAILY_COIN, MAX_AD_PER_DAY,
    )

    catalog = load_catalog()
    daily = {m["id"]: m for m in catalog["daily"]}
    assert daily["attendance"]["reward"]["amount"] == REWARD_COINS[TransactionType.DAILY_COIN]
    assert daily["attendance"]["pro_amount"] == PRO_DAILY_COIN
    assert daily["play_turns"]["reward"]["amount"] == REWARD_COINS[TransactionType.PLAY_MISSION]
    assert daily["play_turns"]["target"] == PLAY_MISSION_TARGET_TURNS
    assert daily["ad_watch"]["reward"]["amount"] == REWARD_COINS[TransactionType.AD_WATCH]
    assert daily["ad_watch"]["target"] == MAX_AD_PER_DAY

    ach = {m["id"]: m for m in catalog["achievement"]}
    assert ach["first_content"]["reward"]["amount"] == REWARD_COINS[TransactionType.FIRST_CONTENT_REWARD]
    assert ach["viral_90"]["reward"]["amount"] == REWARD_COINS[TransactionType.VIRAL_CONTENT_REWARD]
    assert ach["phone_verify"]["reward"] == {"currency": "gem", "amount": 5}


def test_catalog_tutorial_covers_required_features():
    ids = {m["id"] for m in load_catalog()["tutorial"]}
    assert ids == {
        "first_single_play", "first_multi_play", "first_content_create",
        "first_image_gen", "first_bgm_gen",
    }
    assert tutorial_mission("first_bgm_gen")["reward"]["currency"] == "gem"
    assert tutorial_mission("unknown") is None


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
        "tutorial_status": {"first_single_play": True, "first_single_play_claimed": True,
                            "first_image_gen": True},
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

    tut = {m["id"]: m for m in res["tutorial"]}
    assert len(tut) == 5
    assert tut["first_single_play"] == {
        "id": "first_single_play", "reward_coin": 20, "achieved": True, "claimed": True,
    }
    assert tut["first_image_gen"]["achieved"] is True
    assert tut["first_image_gen"]["claimed"] is False
    assert tut["first_image_gen"]["reward_gem"] == 1
    assert tut["first_multi_play"]["achieved"] is False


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

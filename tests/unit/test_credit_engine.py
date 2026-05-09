"""
CreditEngine 단위 테스트
- @firestore.transactional 데코레이터를 __wrapped__ 로 우회하여 순수 비즈니스 로직 검증
- Firestore는 MagicMock으로 대체
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from freezegun import freeze_time

from app.models.transaction import TransactionType, CurrencyType
from app.services.credit_engine import CreditEngine, MAX_AD_PER_DAY, REWARD_COINS
from tests.conftest import make_user_snap

# @firestore.transactional 데코레이터 내부 함수 직접 접근 (google-cloud-firestore _Transactional.to_wrap)
_apply_coin = CreditEngine._apply_coin.to_wrap
_apply_gem = CreditEngine._apply_gem.to_wrap
_apply_daily_coin = CreditEngine._apply_daily_coin.to_wrap
_apply_ad_coin = CreditEngine._apply_ad_coin.to_wrap
_apply_gem_to_coin = CreditEngine._apply_gem_to_coin.to_wrap


def _make_engine(mock_db: MagicMock) -> CreditEngine:
    return CreditEngine(mock_db)


def _setup_user_snap(mock_db: MagicMock, snap: MagicMock) -> None:
    """mock_db의 collection/document/get 체인이 snap을 반환하도록 설정"""
    mock_db.collection.return_value.document.return_value.get.return_value = snap


# ── 코인 지출 ────────────────────────────────────────────────

def test_apply_coin_success(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=100)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_coin(engine, mock_tx, "uid1", -10, TransactionType.CUSTOM_TEXT)

    assert result["balance_after"] == 90
    assert result["amount"] == -10
    assert result["currency"] == CurrencyType.COIN.value
    mock_tx.update.assert_called_once()
    mock_tx.set.assert_called_once()


def test_apply_coin_insufficient(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=5)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    with pytest.raises(ValueError, match="Insufficient coin balance"):
        _apply_coin(engine, mock_tx, "uid1", -10, TransactionType.CUSTOM_TEXT)

    mock_tx.update.assert_not_called()


def test_refund_coin(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=90)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_coin(engine, mock_tx, "uid1", 10, TransactionType.CUSTOM_TEXT_REFUND)

    assert result["balance_after"] == 100
    assert result["amount"] == 10  # 양수 = 환불/수입


# ── 보석 지출 ────────────────────────────────────────────────

def test_apply_gem_success(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(gem=5)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_gem(engine, mock_tx, "uid1", -2, TransactionType.IMAGE_GEN)

    assert result["balance_after"] == 3
    assert result["amount"] == -2
    assert result["currency"] == CurrencyType.GEM.value


def test_apply_gem_insufficient(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(gem=1)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    with pytest.raises(ValueError, match="Insufficient gem balance"):
        _apply_gem(engine, mock_tx, "uid1", -5, TransactionType.IMAGE_GEN)


# ── 출석 코인 ────────────────────────────────────────────────

def test_grant_daily_coin_success(mock_db):
    """last_daily_coin=None → 50코인 지급 + expires_at 설정"""
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=0, last_daily_coin=None)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_daily_coin(engine, mock_tx, "uid1")

    assert result["amount"] == REWARD_COINS[TransactionType.DAILY_COIN]  # 50
    assert result["balance_after"] == 50
    assert result["expires_at"] is not None


def test_grant_daily_coin_already_claimed(mock_db):
    """1시간 전 수령 → ValueError"""
    engine = _make_engine(mock_db)
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    snap = make_user_snap(coin=50, last_daily_coin=recent)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    with pytest.raises(ValueError, match="Daily coin already claimed"):
        _apply_daily_coin(engine, mock_tx, "uid1")


def test_grant_daily_coin_after_24h(mock_db):
    """25시간 전 수령 → 정상 지급"""
    engine = _make_engine(mock_db)
    old = datetime.now(timezone.utc) - timedelta(hours=25)
    snap = make_user_snap(coin=50, last_daily_coin=old)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_daily_coin(engine, mock_tx, "uid1")

    assert result["balance_after"] == 100  # 50 + 50


# ── 광고 코인 ────────────────────────────────────────────────

@freeze_time("2026-05-05")
def test_grant_ad_coin_success(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=0, ad_watch_count=0, last_ad_watch_date="")
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_ad_coin(engine, mock_tx, "uid1")

    assert result["amount"] == REWARD_COINS[TransactionType.AD_WATCH]  # 20
    assert result["balance_after"] == 20


@freeze_time("2026-05-05")
def test_grant_ad_coin_limit_reached(mock_db):
    """오늘 5회 시청 완료 → ValueError"""
    engine = _make_engine(mock_db)
    snap = make_user_snap(
        coin=100, ad_watch_count=MAX_AD_PER_DAY, last_ad_watch_date="2026-05-05"
    )
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    with pytest.raises(ValueError, match=f"Max ad watch limit"):
        _apply_ad_coin(engine, mock_tx, "uid1")


# ── 보석→코인 교환 ────────────────────────────────────────────

def test_gem_to_coin(mock_db):
    """1보석 → 50코인, 단일 트랜잭션에서 보석 -1 + 코인 +50"""
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=0, gem=3)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    result = _apply_gem_to_coin(engine, mock_tx, "uid1", 1)

    assert result["balance_after"] == 50        # coin_balance_after
    assert result["amount"] == 50               # coin +50
    assert result["currency"] == CurrencyType.COIN.value
    assert mock_tx.set.call_count == 2          # gem tx + coin tx


def test_gem_to_coin_insufficient(mock_db):
    engine = _make_engine(mock_db)
    snap = make_user_snap(coin=0, gem=0)
    _setup_user_snap(mock_db, snap)
    mock_tx = MagicMock()

    with pytest.raises(ValueError, match="Insufficient gem balance"):
        _apply_gem_to_coin(engine, mock_tx, "uid1", 1)

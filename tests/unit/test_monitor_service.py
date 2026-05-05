"""
MonitorService 단위 테스트
- 서버 예산 캡 체크
- 유저 일일 한도 체크
"""
from unittest.mock import MagicMock, call

import pytest
from freezegun import freeze_time

from app.models.monitor import RequestType, SERVER_DAILY_BUDGET_KRW, USER_DAILY_LIMIT, COST_KRW
from app.services.monitor_service import MonitorService

# @firestore.transactional 내부 함수 직접 접근 (google-cloud-firestore _Transactional.to_wrap)
_txn_check_user = MonitorService._txn_check_user.to_wrap

FROZEN_DATE = "2026-05-05"


def _budget_snap(total_cost_krw: float = 0, is_blocked: bool = False) -> MagicMock:
    snap = MagicMock()
    snap.exists = True
    snap.to_dict.return_value = {
        "total_cost_krw": total_cost_krw,
        "is_blocked": is_blocked,
    }
    return snap


def _usage_snap(game_next_count: int = 0) -> MagicMock:
    snap = MagicMock()
    snap.exists = True
    snap.to_dict.return_value = {"game_next_count": game_next_count}
    return snap


# ── 서버 예산 캡 ─────────────────────────────────────────────

def test_server_budget_ok(mock_db):
    service = MonitorService(mock_db)
    snap = _budget_snap(total_cost_krw=10_000)
    mock_db.collection.return_value.document.return_value.get.return_value = snap

    service._check_server_budget(FROZEN_DATE)  # 예외 없어야 함


def test_server_budget_exceeded(mock_db):
    """total_cost_krw >= 5만원 → ValueError + is_blocked=True 업데이트"""
    service = MonitorService(mock_db)
    snap = _budget_snap(total_cost_krw=SERVER_DAILY_BUDGET_KRW)
    mock_db.collection.return_value.document.return_value.get.return_value = snap

    with pytest.raises(ValueError, match="예산"):
        service._check_server_budget(FROZEN_DATE)

    mock_db.collection.return_value.document.return_value.update.assert_called_once_with(
        {"is_blocked": True}
    )


def test_server_budget_is_blocked(mock_db):
    """is_blocked=True → 비용 무관하게 즉시 ValueError"""
    service = MonitorService(mock_db)
    snap = _budget_snap(total_cost_krw=0, is_blocked=True)
    mock_db.collection.return_value.document.return_value.get.return_value = snap

    with pytest.raises(ValueError, match="예산"):
        service._check_server_budget(FROZEN_DATE)


def test_server_budget_doc_not_exists(mock_db):
    """Firestore 문서 없음 → 예산 0으로 간주, 통과"""
    service = MonitorService(mock_db)
    snap = MagicMock()
    snap.exists = False
    mock_db.collection.return_value.document.return_value.get.return_value = snap

    service._check_server_budget(FROZEN_DATE)  # 예외 없어야 함


# ── 유저 일일 한도 ────────────────────────────────────────────

def test_user_limit_ok(mock_db):
    """game_next_count=99 < 100 → 통과 + Increment 업데이트"""
    service = MonitorService(mock_db)
    usage_ref = MagicMock()
    snap = _usage_snap(game_next_count=99)
    usage_ref.get.return_value = snap
    mock_tx = MagicMock()

    _txn_check_user(service, mock_tx, usage_ref, FROZEN_DATE, "uid1", RequestType.GAME_NEXT)

    mock_tx.update.assert_called_once()


def test_user_limit_exceeded(mock_db):
    """game_next_count=100 >= 100 → ValueError"""
    service = MonitorService(mock_db)
    usage_ref = MagicMock()
    snap = _usage_snap(game_next_count=USER_DAILY_LIMIT[RequestType.GAME_NEXT])
    usage_ref.get.return_value = snap
    mock_tx = MagicMock()

    with pytest.raises(ValueError, match="한도"):
        _txn_check_user(service, mock_tx, usage_ref, FROZEN_DATE, "uid1", RequestType.GAME_NEXT)


def test_user_limit_new_user(mock_db):
    """사용 기록 없음 → 신규 문서 생성(set), game_next_count=1"""
    service = MonitorService(mock_db)
    usage_ref = MagicMock()
    snap = MagicMock()
    snap.exists = False
    usage_ref.get.return_value = snap
    mock_tx = MagicMock()

    _txn_check_user(service, mock_tx, usage_ref, FROZEN_DATE, "uid1", RequestType.GAME_NEXT)

    mock_tx.set.assert_called_once()
    written_data = mock_tx.set.call_args[0][1]
    assert written_data["game_next_count"] == 1
    assert written_data["uid"] == "uid1"
    assert written_data["date"] == FROZEN_DATE


# ── 통합 흐름 ─────────────────────────────────────────────────

@freeze_time(FROZEN_DATE)
def test_check_and_increment_full_flow(mock_db, mocker):
    """check_and_increment: 예산 OK + 유저 OK → 카운터 증가 + 비용 누적"""
    service = MonitorService(mock_db)
    mocker.patch.object(service, "_check_server_budget")
    mocker.patch.object(service, "_check_and_increment_user")
    mocker.patch.object(service, "_add_server_cost")

    service.check_and_increment("uid1", RequestType.GAME_NEXT)

    service._check_server_budget.assert_called_once_with(FROZEN_DATE)
    service._check_and_increment_user.assert_called_once_with(
        "uid1", FROZEN_DATE, RequestType.GAME_NEXT
    )
    service._add_server_cost.assert_called_once_with(FROZEN_DATE, COST_KRW[RequestType.GAME_NEXT])

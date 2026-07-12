"""크리에이터 스튜디오 정산: 캐시시세 폴백 · 통장등록 · 즉시입금 검증."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.errors import AppError
from app.services.settlement_service import SettlementService


def _doc(exists: bool, data: dict | None = None):
    doc = MagicMock()
    doc.exists = exists
    doc.to_dict.return_value = data or {}
    return doc


def _service_with_user(user_data: dict | None) -> SettlementService:
    """users/{uid}.get()만 필요한 시나리오용 서비스."""
    db = MagicMock()
    svc = SettlementService(db)
    user_doc = _doc(user_data is not None, user_data)
    db.collection.return_value.document.return_value.get.return_value = user_doc
    return svc


PRO_USER = {"creator_grade": {"grade": "pro_creator"}}


# ── 캐시 시세: 문서 부재 시 즉석 계산 폴백 ──────────────────────

def test_cash_rate_falls_back_to_on_demand_compute_when_doc_missing():
    db = MagicMock()
    svc = SettlementService(db)

    def _get_doc(name):
        col = MagicMock()
        if name == "users":
            col.document.return_value.get.return_value = _doc(True, PRO_USER)
        elif name == "platform_stats":
            col.document.return_value.get.return_value = _doc(False)  # 시세 문서 없음
        return col

    db.collection.side_effect = _get_doc
    svc.compute_daily_cash_rate = MagicMock(return_value={
        "cash_rate_krw": 12.5, "date": "2026-07-12", "updated_at": "t",
    })
    svc._get_best_rank = MagicMock(return_value=(30, None))

    result = svc.get_cash_rate("u1")

    svc.compute_daily_cash_rate.assert_called_once()
    assert result["cash_rate_krw"] == 12.5
    assert result["expected_royalty_krw"] == pytest.approx(12.5 * 0.30)


# ── 통장(지급 계좌) 등록/조회 ──────────────────────────────────

def test_register_payout_account_stores_and_returns_masked():
    db = MagicMock()
    svc = SettlementService(db)
    db.collection.return_value.document.return_value.get.return_value = _doc(True, PRO_USER)

    req = SimpleNamespace(
        bank_code="004", account_number="12345678901234",
        account_holder="홍길동", resident_number_last="1234567",
    )
    result = svc.register_payout_account("u1", req)

    saved = db.collection.return_value.document.return_value.update.call_args.args[0]
    assert saved["payout_account"]["account_number"] == "12345678901234"  # 원본 저장
    assert result == {
        "registered": True, "bank_code": "004",
        "account_number": "1234****234", "account_holder": "홍길동",
    }


def test_register_payout_account_requires_pro_creator():
    svc = _service_with_user({"creator_grade": {"grade": "player"}})
    req = SimpleNamespace(bank_code="004", account_number="12345678901234",
                          account_holder="홍길동", resident_number_last="1234567")
    with pytest.raises(PermissionError):
        svc.register_payout_account("u1", req)


def test_get_payout_account_unregistered():
    svc = _service_with_user(PRO_USER)  # payout_account 없음
    assert svc.get_payout_account("u1") == {"registered": False}


# ── 현금화: 계좌 미등록 거부 · 즉시 입금(paid) ─────────────────

def test_cashout_rejected_without_registered_account():
    svc = _service_with_user(PRO_USER)
    with pytest.raises(AppError) as exc:
        svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))
    assert exc.value.code == "PAYOUT_ACCOUNT_NOT_REGISTERED"


def test_cashout_is_paid_immediately_with_registered_account():
    user = {
        **PRO_USER,
        "payout_account": {
            "bank_code": "004", "account_number": "12345678901234",
            "account_holder": "홍길동", "resident_number_last": "1234567",
        },
    }
    db = MagicMock()
    svc = SettlementService(db)
    db.collection.return_value.document.return_value.get.return_value = _doc(True, user)
    svc.get_revenue_summary = MagicMock(return_value={"cashable_cash": 50000})
    svc.credit = MagicMock()
    svc._log_withholding = MagicMock()

    result = svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))

    saved = db.collection.return_value.document.return_value.set.call_args.args[0]
    assert saved["status"] == "paid"          # 일괄지급 없이 즉시 입금
    assert saved["paid_at"] is not None
    assert saved["account_number"] == "1234****234"  # 마스킹 저장
    assert saved["bank_code"] == "004"
    assert result["net_amount"] == 10000 - int(10000 * 0.033)
    svc.credit.apply_cash.assert_called_once()

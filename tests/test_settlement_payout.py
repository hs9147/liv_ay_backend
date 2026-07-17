"""크리에이터 스튜디오 정산: 캐시시세 폴백 · 통장등록(토스 셀러) · 토스 지급/환불 검증."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.errors import AppError
from app.models.transaction import TransactionType
from app.domains.commerce.services.settlement_service import SettlementService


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
ACCOUNT = {
    "bank_code": "004", "account_number": "12345678901234",
    "account_holder": "홍길동", "resident_number_last": "1234567",
    "toss_seller_id": "seller_abc", "toss_seller_status": "PARTIALLY_APPROVED",
}


def _account_req():
    return SimpleNamespace(
        bank_code="004", account_number="12345678901234",
        account_holder="홍길동", resident_number_last="1234567",
    )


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


# ── 통장(지급 계좌) 등록: 토스 셀러 등록 연동 ──────────────────

def test_register_payout_account_registers_toss_seller_and_stores():
    db = MagicMock()
    svc = SettlementService(db)
    db.collection.return_value.document.return_value.get.return_value = _doc(True, PRO_USER)
    svc._payout_api = MagicMock(return_value={
        "ok": True, "sellerId": "seller_abc", "status": "APPROVAL_REQUIRED",
    })

    result = svc.register_payout_account("u1", _account_req())

    svc._payout_api.assert_called_once_with("/sellers", {
        "refSellerId": "u1", "bankCode": "004",
        "accountNumber": "12345678901234", "holderName": "홍길동",
    })
    saved = db.collection.return_value.document.return_value.update.call_args.args[0]
    assert saved["payout_account"]["toss_seller_id"] == "seller_abc"
    assert saved["payout_account"]["account_number"] == "12345678901234"  # 원본 저장
    assert result == {
        "registered": True, "bank_code": "004",
        "account_number": "1234****234", "account_holder": "홍길동",
    }


def test_register_payout_account_fails_without_saving_when_seller_fails():
    db = MagicMock()
    svc = SettlementService(db)
    db.collection.return_value.document.return_value.get.return_value = _doc(True, PRO_USER)
    svc._payout_api = MagicMock(side_effect=AppError("TOSS_PAYOUT_FAILED", reason="INVALID_ACCOUNT"))

    with pytest.raises(AppError) as exc:
        svc.register_payout_account("u1", _account_req())
    assert exc.value.code == "TOSS_SELLER_REGISTRATION_FAILED"
    db.collection.return_value.document.return_value.update.assert_not_called()


def test_register_payout_account_requires_pro_creator():
    svc = _service_with_user({"creator_grade": {"grade": "player"}})
    with pytest.raises(PermissionError):
        svc.register_payout_account("u1", _account_req())


def test_get_payout_account_unregistered():
    svc = _service_with_user(PRO_USER)  # payout_account 없음
    assert svc.get_payout_account("u1") == {"registered": False}


# ── 현금화: 미설정/미등록 거부 · 토스 지급 · 실패 환불 ─────────

def test_cashout_rejected_without_registered_account():
    svc = _service_with_user(PRO_USER)
    with pytest.raises(AppError) as exc:
        svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))
    assert exc.value.code == "PAYOUT_ACCOUNT_NOT_REGISTERED"


def test_cashout_rejected_when_payout_not_configured(monkeypatch):
    # 키 미설정 → _payout_api가 PAYOUT_NOT_CONFIGURED (구버전 계좌의 즉석 셀러 등록 시점)
    user = {**PRO_USER, "payout_account": {k: v for k, v in ACCOUNT.items() if not k.startswith("toss_")}}
    svc = _service_with_user(user)
    svc.credit = MagicMock()
    monkeypatch.setattr(
        svc, "_payout_api",
        MagicMock(side_effect=AppError("PAYOUT_NOT_CONFIGURED")),
    )

    with pytest.raises(AppError) as exc:
        svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))
    assert exc.value.code == "PAYOUT_NOT_CONFIGURED"
    svc.credit.apply_cash.assert_not_called()  # 차감 전에 거절


def _cashout_service(payout_result=None, payout_error=None):
    user = {**PRO_USER, "payout_account": dict(ACCOUNT)}
    db = MagicMock()
    svc = SettlementService(db)
    db.collection.return_value.document.return_value.get.return_value = _doc(True, user)
    svc.get_revenue_summary = MagicMock(return_value={"cashable_cash": 50000})
    svc.credit = MagicMock()
    svc._log_withholding = MagicMock()
    if payout_error is not None:
        svc._payout_api = MagicMock(side_effect=payout_error)
    else:
        svc._payout_api = MagicMock(return_value=payout_result)
    return svc, db


def test_cashout_express_is_paid_immediately():
    svc, db = _cashout_service(payout_result={
        "ok": True, "payoutId": "payout_1", "status": "REQUESTED",
        "scheduleType": "EXPRESS", "payoutDate": None,
    })

    result = svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))

    net = 10000 - int(10000 * 0.033)
    call = svc._payout_api.call_args
    assert call.args[0] == "/request"
    assert call.args[1]["sellerId"] == "seller_abc"
    assert call.args[1]["amount"] == net  # 실수령액 기준 지급

    saved = db.collection.return_value.document.return_value.set.call_args.args[0]
    assert saved["status"] == "paid"
    assert saved["paid_at"] is not None
    assert saved["toss_payout_id"] == "payout_1"
    assert saved["account_number"] == "1234****234"  # 마스킹 저장
    assert result["schedule_type"] == "EXPRESS"
    assert result["net_amount"] == net


def test_cashout_scheduled_is_confirmed_with_payout_date():
    svc, db = _cashout_service(payout_result={
        "ok": True, "payoutId": "payout_2", "status": "REQUESTED",
        "scheduleType": "SCHEDULED", "payoutDate": "2026-07-20",
    })

    result = svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))

    saved = db.collection.return_value.document.return_value.set.call_args.args[0]
    assert saved["status"] == "confirmed"
    assert saved["paid_at"] is None
    assert saved["scheduled_payout_date"] == "2026-07-20"
    assert result["schedule_type"] == "SCHEDULED"
    assert result["payout_date"] == "2026-07-20"


def test_cashout_refunds_cash_when_payout_fails():
    svc, db = _cashout_service(payout_error=AppError("TOSS_PAYOUT_FAILED", reason="boom"))

    with pytest.raises(AppError) as exc:
        svc.request_cashout("u1", SimpleNamespace(cash_amount=10000))
    assert exc.value.code == "TOSS_PAYOUT_FAILED"

    # 차감 1회 + 환불 1회 (CASHOUT_REFUND)
    assert svc.credit.apply_cash.call_count == 2
    refund_call = svc.credit.apply_cash.call_args_list[1]
    assert refund_call.kwargs["amount"] == 10000
    assert refund_call.kwargs["tx_type"] == TransactionType.CASHOUT_REFUND
    db.collection.return_value.document.return_value.set.assert_not_called()  # 문서 미기록

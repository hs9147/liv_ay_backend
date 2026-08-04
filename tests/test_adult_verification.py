"""성인 인증 — 자가 인증 차단, 콜백 위조 차단, 나이 판정.

이 파일이 지키는 성질은 하나다: **클라이언트나 콜백이 보낸 값만으로는
is_adult_verified가 절대 서지 않는다.** 성인 콘텐츠 차단이 이 플래그
하나에 걸려 있고(firestore.rules 포함), 뚫리면 법적 문제가 된다.
"""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.core.errors import AppError, AppPermissionError
from app.domains.trust.routes.auth import (
    AdultVerifyCallbackRequest, AdultVerifyConfirmRequest, adult_verify,
    adult_verify_callback,
)
from app.shared.adult_verification import (
    VerificationResult, get_provider, is_adult, register_provider,
)
from app.shared.user_service import UserService


@pytest.fixture(autouse=True)
def _reset_provider():
    import app.shared.adult_verification as m
    before = m._provider
    m._provider = None
    yield
    m._provider = before


def _svc_with_session(session: dict | None):
    """adultVerifications 문서를 흉내낸 UserService."""
    db = MagicMock()
    ref = db.collection.return_value.document.return_value
    ref.get.return_value.exists = session is not None
    ref.get.return_value.to_dict.return_value = session
    svc = UserService.__new__(UserService)
    svc.db = db
    svc._user_ref = MagicMock()
    return svc, ref


def _provider(result=None):
    p = MagicMock()
    p.fetch_result.return_value = result
    p.start.return_value = "https://provider.example/session/1"
    p.verify_callback_signature.return_value = True
    register_provider(p)
    return p


_SESSION = {"uid": "u1", "method": "pass", "status": "pending"}


# ── 제공사 미연동 = fail closed ────────────────────────────────

class TestFailsClosedWithoutProvider:
    def test_no_provider_is_not_a_pass(self):
        assert get_provider() is None

    def test_start_is_blocked(self):
        svc, _ = _svc_with_session(None)
        with pytest.raises(AppError) as e:
            svc.start_adult_verification("u1", "pass")
        assert e.value.code == "ADULT_VERIFICATION_UNAVAILABLE"

    def test_confirm_is_blocked(self):
        svc, _ = _svc_with_session(_SESSION)
        with pytest.raises(AppError) as e:
            svc.confirm_adult_verification("u1", "v1", "pass")
        assert e.value.code == "ADULT_VERIFICATION_UNAVAILABLE"
        svc._user_ref.assert_not_called()


# ── 자가 인증 차단 ────────────────────────────────────────────

class TestConfirmCannotBeSelfAsserted:
    def test_other_users_session_is_rejected(self):
        _provider(VerificationResult(birth_date=date(1990, 1, 1)))
        svc, _ = _svc_with_session({**_SESSION, "uid": "someone_else"})
        with pytest.raises(AppPermissionError):
            svc.confirm_adult_verification("u1", "v1", "pass")

    def test_method_mismatch_is_rejected(self):
        _provider(VerificationResult(birth_date=date(1990, 1, 1)))
        svc, _ = _svc_with_session(_SESSION)
        with pytest.raises(AppError) as e:
            svc.confirm_adult_verification("u1", "v1", "card")
        assert e.value.code == "AUTH_METHOD_MISMATCH"

    def test_provider_without_result_is_rejected(self):
        _provider(None)  # 아직 인증 완료 전
        svc, _ = _svc_with_session(_SESSION)
        with pytest.raises(AppError) as e:
            svc.confirm_adult_verification("u1", "v1", "pass")
        assert e.value.code == "VERIFICATION_NOT_COMPLETE"

    def test_session_cannot_be_reused(self):
        _provider(VerificationResult(birth_date=date(1990, 1, 1)))
        svc, _ = _svc_with_session({**_SESSION, "status": "consumed"})
        with pytest.raises(AppError) as e:
            svc.confirm_adult_verification("u1", "v1", "pass")
        assert e.value.code == "VERIFICATION_ALREADY_USED"

    def test_status_verified_in_session_alone_does_not_grant(self):
        """세션이 verified여도 제공사 조회가 비면 통과하지 않는다 —
        콜백만으로 세팅된 status를 근거로 삼지 않는다."""
        _provider(None)
        svc, _ = _svc_with_session({**_SESSION, "status": "verified"})
        with pytest.raises(AppError):
            svc.confirm_adult_verification("u1", "v1", "pass")
        svc._user_ref.assert_not_called()


# ── 나이 판정은 서버가 한다 ───────────────────────────────────

class TestAgeIsDecidedByServer:
    def test_minor_is_rejected_and_session_marked(self):
        _provider(VerificationResult(birth_date=date(2010, 1, 1)))
        svc, ref = _svc_with_session(_SESSION)
        with patch("app.shared.user_service.is_adult", return_value=False):
            with pytest.raises(AppPermissionError) as e:
                svc.confirm_adult_verification("u1", "v1", "pass")
        assert e.value.code == "ADULT_VERIFICATION_UNDERAGE"
        assert ref.update.call_args[0][0]["status"] == "rejected_minor"
        svc._user_ref.assert_not_called()

    def test_adult_is_marked_with_evidence(self):
        _provider(VerificationResult(birth_date=date(1990, 5, 3), identity_key="CI-abc"))
        svc, ref = _svc_with_session(_SESSION)
        with patch("app.shared.user_service.is_adult", return_value=True):
            assert svc.confirm_adult_verification("u1", "v1", "pass") == {"is_adult_verified": True}

        written = svc._user_ref.return_value.update.call_args[0][0]
        assert written["is_adult_verified"] is True
        # 판정 결과가 아니라 근거를 남겨야 나중에 재계산할 수 있다
        assert written["adult_birth_date"] == "1990-05-03"
        assert written["adult_identity_key"] == "CI-abc"
        assert ref.update.call_args[0][0]["status"] == "consumed"

    @pytest.mark.parametrize("birth_year,expected", [
        (2007, True),   # 연 나이 19 — 생일 전이어도 성인
        (2008, False),  # 연 나이 18
    ])
    def test_korean_age_boundary(self, birth_year, expected):
        assert is_adult(date(birth_year, 12, 31), today=date(2026, 1, 1)) is expected


# ── 콜백 위조 차단 ────────────────────────────────────────────

class TestCallbackCannotGrantVerification:
    def test_callback_only_records_and_never_sets_the_flag(self):
        """콜백 위조가 곧 성인 인증 통과가 되면 안 된다."""
        _provider()
        svc, ref = _svc_with_session(_SESSION)
        svc.handle_adult_verification_callback("v1", "verified")

        assert ref.update.call_args[0][0]["status"] == "verified"
        svc._user_ref.assert_not_called()  # 유저 문서는 건드리지 않는다

    def test_callback_cannot_undo_a_consumed_session(self):
        _provider()
        svc, ref = _svc_with_session({**_SESSION, "status": "consumed"})
        svc.handle_adult_verification_callback("v1", "failed")
        ref.update.assert_not_called()

    def test_invalid_status_rejected(self):
        _provider()
        svc, _ = _svc_with_session(_SESSION)
        with pytest.raises(AppError) as e:
            svc.handle_adult_verification_callback("v1", "verified_lol")
        assert e.value.code == "INVALID_STATUS"


# ── 라우트 계층 ───────────────────────────────────────────────

def _request(body: bytes = b'{"verification_id":"v1","status":"verified"}'):
    req = MagicMock()

    async def _body():
        return body

    req.body = _body
    req.headers = {}
    return req


class TestRoutes:
    @pytest.mark.asyncio
    async def test_confirm_requires_a_session_id(self):
        """예전에는 본문 없이 호출만 하면 통과였다. 이제 세션을 지목해야 한다."""
        import inspect
        params = inspect.signature(adult_verify).parameters
        assert "body" in params
        assert params["body"].annotation is AdultVerifyConfirmRequest

    @pytest.mark.asyncio
    async def test_callback_rejects_bad_signature(self):
        p = _provider()
        p.verify_callback_signature.return_value = False
        with pytest.raises(HTTPException) as e:
            await adult_verify_callback(_request())
        assert e.value.status_code == 401
        assert e.value.detail["code"] == "INVALID_CALLBACK_SIGNATURE"

    @pytest.mark.asyncio
    async def test_callback_without_provider_is_not_open(self):
        with pytest.raises(HTTPException) as e:
            await adult_verify_callback(_request())
        assert e.value.status_code == 501

    @pytest.mark.asyncio
    async def test_callback_verifies_signature_over_raw_body(self):
        """서명은 파싱 전 원문으로 검증해야 한다 — 재직렬화하면 서명이 깨진다."""
        p = _provider()
        raw = b'{"verification_id":"v1","status":"verified"}'
        svc = MagicMock()
        with patch("app.domains.trust.routes.auth.get_user_service", return_value=svc):
            await adult_verify_callback(_request(raw))
        assert p.verify_callback_signature.call_args[0][0] == raw

    @pytest.mark.asyncio
    async def test_confirm_maps_unavailable_to_501(self):
        svc = MagicMock()
        svc.confirm_adult_verification.side_effect = AppError("ADULT_VERIFICATION_UNAVAILABLE")
        with patch("app.domains.trust.routes.auth.get_user_service", return_value=svc):
            with pytest.raises(HTTPException) as e:
                await adult_verify(
                    body=AdultVerifyConfirmRequest(verification_id="v1", method="pass"),
                    current_user=MagicMock(uid="u1"),
                )
        assert e.value.status_code == 501

    @pytest.mark.asyncio
    async def test_confirm_maps_underage_to_403(self):
        svc = MagicMock()
        svc.confirm_adult_verification.side_effect = AppPermissionError("ADULT_VERIFICATION_UNDERAGE")
        with patch("app.domains.trust.routes.auth.get_user_service", return_value=svc):
            with pytest.raises(HTTPException) as e:
                await adult_verify(
                    body=AdultVerifyConfirmRequest(verification_id="v1", method="pass"),
                    current_user=MagicMock(uid="u1"),
                )
        assert e.value.status_code == 403


def test_callback_request_model_still_parses():
    m = AdultVerifyCallbackRequest.model_validate_json(
        b'{"verification_id":"v1","status":"failed"}'
    )
    assert m.status == "failed"

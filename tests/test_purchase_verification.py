"""인앱결제 영수증 검증.

이 파일이 지키는 성질: **영수증 문자열만으로는 결제가 성립하지 않는다.**
검증이 Mock이던 동안에는 비어 있지 않은 아무 문자열이나 보내면 보석·프로
구독을 무료로 받을 수 있었다.
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.commerce.services.purchase_service import PurchaseService


def _svc():
    svc = PurchaseService.__new__(PurchaseService)
    svc.db = MagicMock()
    return svc


def _settings(**over):
    s = MagicMock()
    s.google_play_key_json = '{"type":"service_account"}'
    s.android_package_name = "com.livay.app"
    s.apple_bundle_id = "com.livay.app"
    s.apple_root_cert_path = "/tmp/root.cer"
    s.is_production = True
    s.iap_mock_receipts = False
    for k, v in over.items():
        setattr(s, k, v)
    return s


def _resp(status=200, body=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body or {}
    r.text = json.dumps(body or {})
    return r


def _http(resp):
    """httpx.AsyncClient를 컨텍스트 매니저째 대체한다."""
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return patch("app.domains.commerce.services.purchase_service.httpx.AsyncClient",
                 return_value=ctx), client


# ── QA 우회는 명시적으로 켠 경우에만 ──────────────────────────

class TestMockBypassIsExplicit:
    @pytest.mark.asyncio
    async def test_missing_app_env_does_not_grant(self):
        """app_env 기본값이 "development"다. 운영에서 APP_ENV가 빠졌을 때
        영수증이 전부 통과하면 안 된다."""
        svc = _svc()
        s = _settings(is_production=False, iap_mock_receipts=False,
                      google_play_key_json=None)
        with patch("app.core.config.get_settings", return_value=s):
            with pytest.raises(AppError) as e:
                await svc._verify_receipt("google_play", "anything", "gem_100")
        assert e.value.code == "PURCHASE_VERIFICATION_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_explicit_flag_bypasses_in_dev(self):
        svc = _svc()
        s = _settings(is_production=False, iap_mock_receipts=True)
        with patch("app.core.config.get_settings", return_value=s):
            ok, order_id = await svc._verify_receipt("google_play", "r" * 20, "gem_100")
        assert ok and order_id.startswith("mock_gem_100_")

    @pytest.mark.asyncio
    async def test_flag_is_ignored_in_production(self):
        svc = _svc()
        s = _settings(is_production=True, iap_mock_receipts=True)
        patcher, client = _http(_resp(404))
        with patch("app.core.config.get_settings", return_value=s), \
             patch.object(svc, "_google_auth_headers", AsyncMock(return_value={})), patcher:
            ok, _ = await svc._verify_receipt("google_play", '{"purchaseToken":"t"}', "gem_100")
        assert ok is False


# ── 설정 누락 = 검증 불가 ≠ 통과 ──────────────────────────────

class TestFailsClosedWithoutConfig:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", ["google_play_key_json", "android_package_name"])
    async def test_google_missing_config_raises(self, missing):
        svc = _svc()
        with patch("app.core.config.get_settings", return_value=_settings(**{missing: None})):
            with pytest.raises(AppError) as e:
                await svc._verify_google_play('{"purchaseToken":"t"}', "gem_100")
        assert e.value.code == "PURCHASE_VERIFICATION_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_apple_missing_config_raises(self):
        svc = _svc()
        with patch("app.core.config.get_settings", return_value=_settings(apple_root_cert_path=None)):
            with pytest.raises(AppError) as e:
                await svc._verify_app_store_v2("jws")
        assert e.value.code == "PURCHASE_VERIFICATION_UNAVAILABLE"


# ── Google Play 소비형 ────────────────────────────────────────

class TestGooglePlayProduct:
    async def _run(self, resp_body, status=200, product_id="gem_100"):
        svc = _svc()
        patcher, client = _http(_resp(status, resp_body))
        with patch("app.core.config.get_settings", return_value=_settings()), \
             patch.object(svc, "_google_auth_headers", AsyncMock(return_value={"Authorization": "Bearer x"})), \
             patcher:
            result = await svc._verify_google_play('{"purchaseToken":"tok"}', product_id)
        return result, client

    @pytest.mark.asyncio
    async def test_purchased_state_is_accepted(self):
        (ok, order_id), _ = await self._run({"purchaseState": 0, "orderId": "GPA.1"})
        assert (ok, order_id) == (True, "GPA.1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [1, 2])
    async def test_cancelled_or_pending_is_rejected(self, state):
        """1=취소, 2=보류(결제 미완료). 지급하면 안 된다."""
        (ok, _), _ = await self._run({"purchaseState": state, "orderId": "GPA.1"})
        assert ok is False

    @pytest.mark.asyncio
    async def test_missing_order_id_is_rejected(self):
        """orderId가 멱등 락의 키다. 없으면 재생 공격을 막을 수 없다."""
        (ok, _), _ = await self._run({"purchaseState": 0})
        assert ok is False

    @pytest.mark.asyncio
    async def test_non_200_is_rejected(self):
        (ok, _), _ = await self._run({}, status=404)
        assert ok is False

    @pytest.mark.asyncio
    async def test_product_id_is_part_of_the_lookup(self):
        """다른 상품의 토큰을 비싼 상품에 붙이는 시도는 URL 불일치로 걸린다."""
        _, client = await self._run({"purchaseState": 0, "orderId": "GPA.1"},
                                    product_id="gem_9999")
        assert "/purchases/products/gem_9999/tokens/tok" in client.get.call_args[0][0]

    @pytest.mark.asyncio
    async def test_empty_receipt_is_rejected_before_any_call(self):
        svc = _svc()
        assert await svc._verify_google_play("", "gem_100") == (False, "")


# ── Google Play 구독 ──────────────────────────────────────────

class TestGoogleSubscription:
    async def _run(self, body, product_id="pro_monthly"):
        svc = _svc()
        patcher, _ = _http(_resp(200, body))
        with patch("app.core.config.get_settings", return_value=_settings()), \
             patch.object(svc, "_google_auth_headers", AsyncMock(return_value={})), patcher:
            return await svc._verify_google_subscription('{"purchaseToken":"tok"}', product_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [
        "SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
    ])
    async def test_active_states_accepted(self, state):
        ok, order_id = await self._run({
            "subscriptionState": state,
            "lineItems": [{"productId": "pro_monthly"}],
            "latestOrderId": "GPA.sub.1",
        })
        assert (ok, order_id) == (True, "GPA.sub.1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [
        "SUBSCRIPTION_STATE_CANCELED", "SUBSCRIPTION_STATE_EXPIRED",
        "SUBSCRIPTION_STATE_ON_HOLD", "SUBSCRIPTION_STATE_PAUSED",
    ])
    async def test_inactive_states_rejected(self, state):
        ok, _ = await self._run({
            "subscriptionState": state,
            "lineItems": [{"productId": "pro_monthly"}],
            "latestOrderId": "GPA.sub.1",
        })
        assert ok is False

    @pytest.mark.asyncio
    async def test_product_mismatch_rejected(self):
        """subscriptionsv2는 URL에 productId가 없다. 응답으로 대조하지 않으면
        싼 구독 토큰으로 비싼 구독을 받을 수 있다."""
        ok, _ = await self._run({
            "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
            "lineItems": [{"productId": "some_cheap_sub"}],
            "latestOrderId": "GPA.sub.1",
        }, product_id="pro_monthly")
        assert ok is False

    @pytest.mark.asyncio
    async def test_missing_order_id_rejected(self):
        ok, _ = await self._run({
            "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
            "lineItems": [{"productId": "pro_monthly"}],
        })
        assert ok is False


# ── Apple StoreKit 2 ──────────────────────────────────────────

class TestAppStoreV2:
    @pytest.mark.asyncio
    async def test_unsigned_jwt_is_rejected(self):
        """서명 없이 payload만 읽으면 아무나 JWT를 만들어 보낼 수 있었다."""
        import jwt as pyjwt
        svc = _svc()
        forged = pyjwt.encode(
            {"transactionId": "1000", "bundleId": "com.livay.app"}, "attacker", algorithm="HS256",
        )
        with patch("app.core.config.get_settings", return_value=_settings()):
            ok, _ = await svc._verify_app_store_v2(forged)
        assert ok is False, "x5c 없는 JWS는 거부해야 한다"

    @pytest.mark.asyncio
    async def test_bundle_id_mismatch_rejected(self):
        """다른 앱의 유효한 영수증을 가져다 쓰는 것을 막는다."""
        svc = _svc()
        leaf = MagicMock()
        with patch("app.core.config.get_settings", return_value=_settings()), \
             patch("jwt.get_unverified_header", return_value={"x5c": ["a"], "alg": "ES256"}), \
             patch.object(PurchaseService, "_verify_apple_cert_chain", return_value=leaf), \
             patch("jwt.decode", return_value={"transactionId": "1", "bundleId": "com.other.app"}):
            ok, _ = await svc._verify_app_store_v2("jws")
        assert ok is False

    @pytest.mark.asyncio
    async def test_api_rejection_overrides_valid_signature(self):
        """서명이 맞아도 환불·취소된 트랜잭션일 수 있다."""
        svc = _svc()
        with patch("app.core.config.get_settings", return_value=_settings()), \
             patch("jwt.get_unverified_header", return_value={"x5c": ["a"], "alg": "ES256"}), \
             patch.object(PurchaseService, "_verify_apple_cert_chain", return_value=MagicMock()), \
             patch("jwt.decode", return_value={"transactionId": "1", "bundleId": "com.livay.app"}), \
             patch.object(svc, "_verify_transaction_via_api", AsyncMock(return_value=False)):
            ok, _ = await svc._verify_app_store_v2("jws")
        assert ok is False

    @pytest.mark.asyncio
    async def test_valid_transaction_accepted(self):
        svc = _svc()
        with patch("app.core.config.get_settings", return_value=_settings()), \
             patch("jwt.get_unverified_header", return_value={"x5c": ["a"], "alg": "ES256"}), \
             patch.object(PurchaseService, "_verify_apple_cert_chain", return_value=MagicMock()), \
             patch("jwt.decode", return_value={"transactionId": "txn-1", "bundleId": "com.livay.app"}), \
             patch.object(svc, "_verify_transaction_via_api", AsyncMock(return_value=True)):
            assert await svc._verify_app_store_v2("jws") == (True, "txn-1")

    @pytest.mark.asyncio
    async def test_missing_transaction_id_rejected(self):
        svc = _svc()
        with patch("app.core.config.get_settings", return_value=_settings()), \
             patch("jwt.get_unverified_header", return_value={"x5c": ["a"], "alg": "ES256"}), \
             patch.object(PurchaseService, "_verify_apple_cert_chain", return_value=MagicMock()), \
             patch("jwt.decode", return_value={"bundleId": "com.livay.app"}):
            ok, _ = await svc._verify_app_store_v2("jws")
        assert ok is False


def test_unknown_store_is_rejected():
    import asyncio
    svc = _svc()
    with patch("app.core.config.get_settings", return_value=_settings()):
        with pytest.raises(AppError) as e:
            asyncio.run(svc._verify_receipt("some_store", "r", "gem_100"))
    assert e.value.code == "UNKNOWN_STORE"

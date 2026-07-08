"""
인앱 결제 서비스
- Google Play / App Store 영수증 검증
- 보석 지급 + 광고 끊기 시간 설정
- 프로 구독 처리 (자동갱신 구독)
- Apple: App Store Server API v2 (JWS 검증)
- Google: androidpublisher v3 (products + subscriptionsv2)
"""
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
import jwt
from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore import Client

from app.core.errors import AppError
from app.models.settlement import PRODUCT_MAP
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PurchaseService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)

    def get_products(self) -> list[dict]:
        return list(PRODUCT_MAP.values())

    async def process_purchase(
        self,
        uid: str,
        product_id: str,
        store: str,
        store_receipt: str,
    ) -> dict:
        """
        인앱 결제 처리
        1. 영수증 검증
        2. 중복 결제 방지
        3. 보석 지급
        4. 광고 끊기 시간 설정 (결제 시각 기준, 중첩 불가)
        5. 프로 구독 처리
        """
        product = PRODUCT_MAP.get(product_id)
        if not product:
            raise AppError("UNKNOWN_PRODUCT", product_id=product_id)

        # 영수증 검증
        receipt_valid, order_id = await self._verify_receipt(store, store_receipt, product_id)
        if not receipt_valid:
            raise AppError("INVALID_RECEIPT")

        now = _now()
        price = product.get("price_krw", 0)

        # 중복 결제 방지 — order_id 멱등 락 (지급 전 원자적 선점)
        self._claim_order(uid, product_id, order_id, price, now)

        user_ref = self.db.collection("users").document(uid)
        user_data = user_ref.get().to_dict() or {}

        result = {"product_id": product_id, "message": ""}

        # 보석 지급
        gem_amount = product.get("gem_amount", 0)
        gem_rate = price / gem_amount if price > 0 and product.get("gem_amount", 0) > 0 else 0

        if gem_amount > 0:
            tx = self.credit.apply_gem(
                uid=uid,
                amount=gem_amount,
                rate=gem_rate,
                tx_type=TransactionType.PURCHASE_GEM,
            )
            result["gem_balance"] = tx["balance_after"]
            result["message"] = f"{gem_amount}보석이 지급되었습니다."

        # 광고 끊기 설정 (결제 시각 기준 + 시간, 중첩 불가)
        ad_off_hours = product.get("ad_off_hours", 0)
        if ad_off_hours > 0:
            ad_no_expiry = now + timedelta(hours=ad_off_hours)
            user_ref.update({"credits.ad_no_expiry": ad_no_expiry})
            result["ad_off_until"] = ad_no_expiry.isoformat()

        # 프로 구독 처리
        if product_id == "pro_monthly":
            result.update(self._process_pro_subscription(uid, user_data, now))

        logger.info(f"Purchase processed: uid={uid}, product={product_id}, order={order_id}")
        return result

    def _process_pro_subscription(self, uid: str, user_data: dict, now: datetime) -> dict:
        """프로 구독 활성화 + 월 150보석 지급"""
        user_ref = self.db.collection("users").document(uid)
        expires_at = now + timedelta(days=30)
        price_krw = 11000

        user_ref.update({
            "subscription.plan": "pro",
            "subscription.started_at": now,
            "subscription.expires_at": expires_at,
            "subscription.next_gem_grant": now + timedelta(days=30),
        })

        # 월정액 150보석 지급
        self.credit.apply_gem(
            uid=uid,
            amount=150,
            rate=price_krw / 150,
            tx_type=TransactionType.PRO_MONTHLY_GEM,
        )

        return {
            "message": "프로 구독이 활성화되었습니다. 150보석 지급.",
            "subscription_expires_at": expires_at.isoformat(),
            "price_applied": price_krw,
        }

    # ── 영수증 검증 ──────────────────────────────────────────────

    async def _verify_receipt(
        self, store: str, receipt: str, product_id: str
    ) -> tuple[bool, str]:
        from app.core.config import get_settings
        settings = get_settings()

        if not settings.is_production:
            mock_order_id = f"mock_{product_id}_{receipt[:8]}"
            return True, mock_order_id

        if store == "google_play":
            if product_id == "pro_monthly":
                return await self._verify_google_subscription(receipt, product_id)
            return await self._verify_google_play(receipt, product_id)
        elif store == "app_store":
            return await self._verify_app_store_v2(receipt)
        else:
            raise AppError("UNKNOWN_STORE", store=store)

    # ── Google Play ──────────────────────────────────────────────

    async def _verify_google_play(self, receipt: str, product_id: str) -> tuple[bool, str]:
        """Google Play Developer API — 소비형 상품 검증"""
        # TODO: 별도 백로그 이슈로 분리 (Google Play Developer API + 서비스계정 키 시크릿 매니저 등록)
        # 본 지시서(docs/work-order-v1.md)에 따라 Mock 유지
        purchase_token = self._extract_google_token(receipt)
        if not purchase_token:
            return False, ""

        logger.info(f"[_verify_google_play MOCK] receipt: {receipt[:30]}..., product_id: {product_id}")
        order_id = f"gp_mock_{purchase_token[:16]}"
        return True, order_id

    async def _verify_google_subscription(self, receipt: str, product_id: str) -> tuple[bool, str]:
        """Google Play Developer API — 구독 상품 검증 (subscriptions v2)"""
        # TODO: 별도 백로그 이슈로 분리 (Google Play Developer API + 서비스계정 키 시크릿 매니저 등록)
        # 본 지시서(docs/work-order-v1.md)에 따라 Mock 유지
        purchase_token = self._extract_google_token(receipt)
        if not purchase_token:
            return False, ""

        logger.info(f"[_verify_google_subscription MOCK] receipt: {receipt[:30]}..., product_id: {product_id}")
        order_id = f"gpsub_mock_{purchase_token[:16]}"
        return True, order_id

    @staticmethod
    def _extract_google_token(receipt: str) -> str:
        try:
            receipt_data = json.loads(receipt)
            return receipt_data.get("purchaseToken") or receipt_data.get("token", "")
        except (json.JSONDecodeError, AttributeError):
            return receipt

    @staticmethod
    async def _google_auth_headers(key_json: str) -> dict:
        import google.oauth2.service_account as _sa
        import google.auth.transport.requests as _gr

        key_data = json.loads(key_json)
        credentials = _sa.Credentials.from_service_account_info(
            key_data,
            scopes=["https://www.googleapis.com/auth/androidpublisher"],
        )
        credentials.refresh(_gr.Request())
        return {"Authorization": f"Bearer {credentials.token}"}

    # ── Apple App Store Server API v2 ────────────────────────────

    async def _verify_app_store_v2(self, receipt: str) -> tuple[bool, str]:
        """
        Apple StoreKit 2 JWS 트랜잭션 검증.
        """
        # TODO: 별도 백로그 이슈로 분리 (App Store Server API JWT 서명 등)
        # 본 지시서(docs/work-order-v1.md)에 따라 Mock 유지
        try:
            payload = jwt.decode(receipt, options={"verify_signature": False})
            transaction_id = payload.get("transactionId", "")
        except Exception:
            transaction_id = ""

        if not transaction_id:
            # Mock transaction id if receipt is not valid JWT
            transaction_id = f"as_mock_{receipt[:16]}"

        logger.info(f"[_verify_app_store_v2 MOCK] receipt: {receipt[:30]}...")
        return True, transaction_id

    @staticmethod
    def _verify_apple_cert_chain(x5c: list[str], root_cert_path: str):
        """StoreKit2 JWS의 x5c 인증서 체인을 검증하고 leaf 인증서를 반환한다.
        - 체인 내부 서명(leaf ← intermediate ← root)을 암호학적으로 검증
        - 최상위 인증서를 신뢰된 Apple Root CA(설정 파일)에 고정(pinning)
        - 각 인증서 유효기간 확인
        검증 실패 시 예외를 발생시킨다."""
        import base64
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        with open(root_cert_path, "rb") as f:
            root_bytes = f.read()
        try:
            trusted_root = x509.load_pem_x509_certificate(root_bytes)
        except ValueError:
            trusted_root = x509.load_der_x509_certificate(root_bytes)

        certs = [x509.load_der_x509_certificate(base64.b64decode(c)) for c in x5c]
        if not certs:
            raise AppError("INVALID_RECEIPT")

        now = datetime.now(timezone.utc)
        for cert in certs:
            not_before = getattr(cert, "not_valid_before_utc", None) \
                or cert.not_valid_before.replace(tzinfo=timezone.utc)
            not_after = getattr(cert, "not_valid_after_utc", None) \
                or cert.not_valid_after.replace(tzinfo=timezone.utc)
            if not (not_before <= now <= not_after):
                raise AppError("INVALID_RECEIPT")

        # 체인 내부 서명 검증 (각 인증서는 다음 인증서가 서명)
        for i in range(len(certs) - 1):
            PurchaseService._verify_cert_signed_by(certs[i], certs[i + 1])

        # 최상위 인증서를 신뢰된 Apple Root CA에 고정
        top = certs[-1]
        if top.fingerprint(hashes.SHA256()) != trusted_root.fingerprint(hashes.SHA256()):
            PurchaseService._verify_cert_signed_by(top, trusted_root)

        return certs[0]

    @staticmethod
    def _verify_cert_signed_by(cert, issuer) -> None:
        """cert가 issuer의 공개키로 서명되었는지 검증한다 (실패 시 InvalidSignature)."""
        from cryptography.hazmat.primitives.asymmetric import ec, padding
        pub = issuer.public_key()
        if isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(cert.signature_hash_algorithm))
        else:
            pub.verify(cert.signature, cert.tbs_certificate_bytes, padding.PKCS1v15(), cert.signature_hash_algorithm)

    async def _verify_transaction_via_api(self, transaction_id: str, settings) -> bool:
        """App Store Server API v2로 트랜잭션 조회"""
        token = self._generate_apple_jwt(settings)
        url = f"https://api.storekit.itunes.apple.com/inApps/v1/transactions/{transaction_id}"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})

        if resp.status_code == 404:
            # 샌드박스 환경
            url = f"https://api.storekit-sandbox.itunes.apple.com/inApps/v1/transactions/{transaction_id}"
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})

        if resp.status_code != 200:
            logger.warning(f"App Store API v2 failed: {resp.status_code} {resp.text[:200]}")
            return False

        return True

    @staticmethod
    def _generate_apple_jwt(settings) -> str:
        """App Store Server API v2 인증용 JWT 생성 (ES256)"""
        now = int(time.time())
        payload = {
            "iss": settings.apple_api_issuer_id,
            "iat": now,
            "exp": now + 3600,
            "aud": "appstoreconnect-v1",
            "bid": settings.apple_bundle_id,
        }
        headers = {
            "alg": "ES256",
            "kid": settings.apple_api_key_id,
            "typ": "JWT",
        }
        private_key = settings.apple_api_private_key.replace("\\n", "\n")
        return jwt.encode(payload, private_key, algorithm="ES256", headers=headers)

    # ── Apple Legacy (StoreKit 1 호환) ───────────────────────────

    async def _verify_app_store_legacy(self, receipt: str) -> tuple[bool, str]:
        """Apple verifyReceipt API (StoreKit 1 호환, deprecated)"""
        from app.core.config import get_settings
        settings = get_settings()

        payload = {
            "receipt-data": receipt,
            "password": settings.apple_shared_secret,
            "exclude-old-transactions": True,
        }

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post("https://buy.itunes.apple.com/verifyReceipt", json=payload)
            data = resp.json()

            if data.get("status") == 21007:
                resp = await client.post("https://sandbox.itunes.apple.com/verifyReceipt", json=payload)
                data = resp.json()

        if data.get("status") != 0:
            logger.warning(f"App Store verification failed: status={data.get('status')}")
            return False, ""

        latest = data.get("latest_receipt_info") or []
        if isinstance(latest, list) and latest:
            order_id = latest[-1].get("transaction_id", "")
        else:
            in_app = (data.get("receipt") or {}).get("in_app") or []
            order_id = in_app[-1].get("transaction_id", "") if in_app else ""

        if not order_id:
            return False, ""

        return True, order_id

    # ── 공통 ─────────────────────────────────────────────────────

    def _claim_order(
        self, uid: str, product_id: str, order_id: str, price_krw: int, ts: datetime
    ) -> None:
        """결제 멱등 락 — order_id 문서를 원자적으로 선점한다.
        이미 존재하면(동시/재생 요청) AlreadyExists → 중복 결제로 거부한다.
        보석 지급 '전'에 호출하여 재생 공격으로 인한 중복 지급을 차단한다."""
        try:
            self.db.collection("purchases").document(order_id).create({
                "order_id": order_id,
                "uid": uid,
                "product_id": product_id,
                "price_krw": price_krw,
                "created_at": ts,
            })
        except AlreadyExists:
            raise AppError("DUPLICATE_ORDER")

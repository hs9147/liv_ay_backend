"""
인앱 결제 서비스
- Google Play / App Store 영수증 검증
- 보석 지급 + 광고 끊기 시간 설정
- 프로 구독 처리
- 광고 끊기: 결제 시각 기준 + 시간 (중첩 불가)
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from google.cloud.firestore import Client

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
            raise ValueError(f"Unknown product: {product_id}")

        # 영수증 검증
        receipt_valid, order_id = await self._verify_receipt(store, store_receipt, product_id)
        if not receipt_valid:
            raise ValueError("Invalid receipt")

        # 중복 결제 방지
        if self._is_duplicate_order(order_id):
            raise ValueError("Duplicate order")

        now = _now()
        user_ref = self.db.collection("users").document(uid)
        user_data = user_ref.get().to_dict() or {}

        result = {"product_id": product_id, "message": ""}

        # 보석 지급
        price = product.get("price_krw", 0)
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

        # 결제 기록
        self._record_purchase(uid, product_id, order_id, price, now)

        logger.info(f"Purchase processed: uid={uid}, product={product_id}, order={order_id}")
        return result

    def _process_pro_subscription(self, uid: str, user_data: dict, now: datetime) -> dict:
        """프로 구독 활성화 + 월 60보석 지급"""
        user_ref = self.db.collection("users").document(uid)
        expires_at = now + timedelta(days=30)

        plan = user_data.get("subscription", {}).get("plan", "free")
        price_krw = 22000 if plan == "free" else 29000  # 첫달 할인

        user_ref.update({
            "subscription.plan": "pro",
            "subscription.started_at": now,
            "subscription.expires_at": expires_at,
            "subscription.next_gem_grant": now,
        })

        # 월정액 60보석 지급
        self.credit.apply_gem(
            uid=uid,
            amount=60,
            rate=price_krw / 60,
            tx_type=TransactionType.PRO_MONTHLY_GEM,
        )

        return {
            "message": f"프로 구독이 활성화되었습니다. 60보석 지급.",
            "subscription_expires_at": expires_at.isoformat(),
            "price_applied": price_krw,
        }

    async def _verify_receipt(
        self, store: str, receipt: str, product_id: str
    ) -> tuple[bool, str]:
        """
        영수증 검증
        개발 환경: Mock 검증 (항상 통과)
        운영 환경: Google Play API / Apple App Store API 호출
        """
        from app.core.config import get_settings
        settings = get_settings()

        if not settings.is_production:
            # 개발 환경: Mock
            mock_order_id = f"mock_{product_id}_{receipt[:8]}"
            return True, mock_order_id

        if store == "google_play":
            return await self._verify_google_play(receipt, product_id)
        elif store == "app_store":
            return await self._verify_app_store(receipt)
        else:
            raise ValueError(f"Unknown store: {store}")

    async def _verify_google_play(self, receipt: str, product_id: str) -> tuple[bool, str]:
        """Google Play Developer API로 영수증 검증."""
        from app.core.config import get_settings
        settings = get_settings()

        if not settings.android_package_name or not settings.google_play_key_json:
            raise ValueError("Google Play credentials not configured (ANDROID_PACKAGE_NAME, GOOGLE_PLAY_KEY_JSON)")

        try:
            receipt_data = json.loads(receipt)
            purchase_token = receipt_data.get("purchaseToken") or receipt_data.get("token", "")
        except (json.JSONDecodeError, AttributeError):
            purchase_token = receipt

        if not purchase_token:
            return False, ""

        import google.oauth2.service_account as _sa
        import google.auth.transport.requests as _gr

        key_data = json.loads(settings.google_play_key_json)
        credentials = _sa.Credentials.from_service_account_info(
            key_data,
            scopes=["https://www.googleapis.com/auth/androidpublisher"],
        )
        credentials.refresh(_gr.Request())

        url = (
            f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
            f"/{settings.android_package_name}/purchases/products/{product_id}/tokens/{purchase_token}"
        )
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {credentials.token}"})

        if resp.status_code != 200:
            logger.warning(f"Google Play verification failed: {resp.status_code} {resp.text[:200]}")
            return False, ""

        data = resp.json()
        if data.get("purchaseState") != 0:  # 0=Purchased, 1=Canceled, 2=Pending
            return False, ""

        order_id = data.get("orderId") or f"gp_{purchase_token[:16]}"
        return True, order_id

    async def _verify_app_store(self, receipt: str) -> tuple[bool, str]:
        """Apple verifyReceipt API로 영수증 검증."""
        from app.core.config import get_settings
        settings = get_settings()

        if not settings.apple_shared_secret:
            raise ValueError("Apple shared secret not configured (APPLE_SHARED_SECRET)")

        payload = {
            "receipt-data": receipt,
            "password": settings.apple_shared_secret,
            "exclude-old-transactions": True,
        }

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post("https://buy.itunes.apple.com/verifyReceipt", json=payload)
            data = resp.json()

            if data.get("status") == 21007:
                # 샌드박스 영수증 → 샌드박스로 재시도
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

    def _is_duplicate_order(self, order_id: str) -> bool:
        """중복 결제 방지"""
        try:
            doc = self.db.collection("purchases").document(order_id).get()
            return doc.exists
        except Exception:
            return False

    def _record_purchase(
        self, uid: str, product_id: str, order_id: str, price_krw: int, ts: datetime
    ) -> None:
        """결제 기록 저장"""
        try:
            self.db.collection("purchases").document(order_id).set({
                "order_id": order_id,
                "uid": uid,
                "product_id": product_id,
                "price_krw": price_krw,
                "created_at": ts,
            })
        except Exception as e:
            logger.error(f"Purchase record failed: {e}")

"""
인앱 결제 서비스
- Google Play / App Store 영수증 검증
- 보석 지급 + 광고 끊기 시간 설정
- 프로 구독 처리
- 광고 끊기: 결제 시각 기준 + 시간 (중첩 불가)
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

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
        """Google Play 영수증 검증 (운영 시 구현)"""
        # TODO: google-auth + androidpublisher API 연동
        logger.warning("Google Play receipt verification not implemented")
        return True, f"gp_{receipt[:16]}"

    async def _verify_app_store(self, receipt: str) -> tuple[bool, str]:
        """App Store 영수증 검증 (운영 시 구현)"""
        # TODO: Apple verifyReceipt API 연동
        logger.warning("App Store receipt verification not implemented")
        return True, f"as_{receipt[:16]}"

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

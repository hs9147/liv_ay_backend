"""환불 처리 서비스"""
import logging
from datetime import datetime, timezone
from google.cloud import firestore
from app.core.errors import AppError
from app.models.settlement import PRODUCT_MAP, PRO_PERIOD_DAYS, PRO_PRICE_KRW
from app.models.transaction import TransactionType
from app.shared.credit_engine import CreditEngine

logger = logging.getLogger(__name__)


class RefundService:
    """젬 구매 환불 처리 (7일 이내, 미사용분 안분 환불)"""

    def __init__(self, db: firestore.Client):
        self.db = db
        self.credit_engine = CreditEngine(db)

    async def refund_gem_purchase(self, uid: str, order_id: str, reason: str | None = None) -> dict:
        """
        젬 구매 환불
        - 7일 이내 구매
        - 미사용분만 환불하며, 환불액은 실제 결제금액을 미사용 수량으로 안분한다
          (정가가 아닌 결제금액 기준이라 패키지 할인율이 그대로 반영된다)

        Returns:
            {
                "refunded": bool,
                "refund_amount_krw": int,
                "gem_deducted": int,
                "gem_balance": int,
                "message": str
            }
        """
        # 1. 주문 조회 (토스 결제 또는 IAP)
        toss_order = self.db.collection("toss_orders").document(order_id).get()
        iap_order = self.db.collection("purchases").document(order_id).get()

        order_doc = toss_order if toss_order.exists else (iap_order if iap_order.exists else None)

        if not order_doc:
            raise AppError("ORDER_NOT_FOUND", detail=f"Order {order_id} not found")

        order_data = order_doc.to_dict()

        # 2. 주문 소유자 검증
        if order_data.get("uid") != uid:
            raise AppError("UNAUTHORIZED_ORDER", detail="Order does not belong to user")

        # 3. 주문 상태 확인
        if order_data.get("status") != "confirmed":
            raise AppError("ORDER_NOT_CONFIRMED", detail="Only confirmed orders can be refunded")

        # 4. 이미 환불된 주문인지 확인
        if order_data.get("refunded"):
            raise AppError("ALREADY_REFUNDED", detail="Order already refunded")

        # 5. 구매 일자 확인 (7일 이내)
        confirmed_at = order_data.get("confirmed_at")
        if not confirmed_at:
            raise AppError("INVALID_ORDER_DATA", detail="Order has no confirmation timestamp")

        now = datetime.now(timezone.utc)
        # Firestore Timestamp를 datetime으로 변환
        if hasattr(confirmed_at, "timestamp"):
            confirmed_dt = datetime.fromtimestamp(confirmed_at.timestamp(), tz=timezone.utc)
        else:
            confirmed_dt = confirmed_at

        days_since_purchase = (now - confirmed_dt).total_seconds() / 86400
        if days_since_purchase > 7:
            raise AppError("REFUND_PERIOD_EXPIRED", detail=f"Refund period expired ({int(days_since_purchase)} days since purchase)")

        # 6. 상품 정보 조회
        product_id = order_data.get("product_id")
        product = PRODUCT_MAP.get(product_id)
        if not product:
            raise AppError("INVALID_PRODUCT", detail=f"Product {product_id} not found")

        gem_amount = product.get("gem_amount", 0)
        paid_krw = product.get("price_krw", 0)
        if gem_amount <= 0:
            raise AppError("INVALID_PRODUCT", detail=f"Product {product_id} grants no gems")

        # 7. 환불 가능 수량 — 젬은 잔액 하나로 관리되어 주문별 잔량을 따로 셀 수 없다.
        #    잔액이 구매 수량보다 적으면 그 차이는 이미 사용한 것으로 본다.
        current_gem = self.credit_engine.sweep_expired_gems(uid)
        refundable_gem = min(gem_amount, current_gem)
        if refundable_gem <= 0:
            raise AppError("GEM_ALREADY_USED", detail="No unused gems left from this order")

        # 8. 미사용분 안분
        refund_amount_krw = round(paid_krw * refundable_gem / gem_amount)

        # 9. 환불한 만큼 젬 회수
        tx = self.credit_engine.apply_gem(
            uid=uid,
            amount=-refundable_gem,
            rate=0,
            tx_type=TransactionType.PURCHASE_REFUND,
        )

        # 10. 주문 상태 업데이트 (환불 완료)
        order_doc.reference.update({
            "refunded": True,
            "refunded_at": firestore.SERVER_TIMESTAMP,
            "refund_reason": reason or "고객 요청",
            "refund_amount_krw": refund_amount_krw,
        })

        # 11. 환불 기록 생성
        refund_ref = self.db.collection("refunds").document()
        refund_ref.set({
            "refund_id": refund_ref.id,
            "uid": uid,
            "order_id": order_id,
            "product_id": product_id,
            "refund_amount_krw": refund_amount_krw,
            "gem_deducted": refundable_gem,
            "gem_purchased": gem_amount,
            "reason": reason or "고객 요청",
            "created_at": firestore.SERVER_TIMESTAMP,
        })

        logger.info(
            f"Gem refund completed: uid={uid}, order_id={order_id}, "
            f"gem={refundable_gem}/{gem_amount}, krw={refund_amount_krw}"
        )

        return {
            "refunded": True,
            "refund_amount_krw": refund_amount_krw,
            "gem_deducted": refundable_gem,
            "gem_balance": tx["balance_after"],
            "message": f"{refund_amount_krw:,}원 환불이 완료되었습니다. (미사용 젬 {refundable_gem}개 차감)",
        }


class SubscriptionService:
    """Pro 구독 관리"""

    def __init__(self, db: firestore.Client):
        self.db = db

    async def cancel_subscription(self, uid: str, subscription_id: str | None = None) -> dict:
        """
        Pro 구독 해지 — 잔여기간 일할 환불 후 즉시 종료

        보석을 하루치씩 지급하므로 경과일까지는 제공이 끝난 상태다. 남은 일수만
        결제금액에서 일할로 떼어 환불하고, 환불한 기간은 더 제공하지 않으므로
        구독은 그 자리에서 종료한다.

        Returns:
            {
                "canceled": bool,
                "cancel_type": "prorated_refund",
                "expires_at": str,
                "used_days": int,
                "remaining_days": int,
                "refund_amount_krw": int,
                "message": str
            }
        """
        # 1. 구독 상태 확인
        user_ref = self.db.collection("users").document(uid)
        user_doc = user_ref.get()
        if not user_doc.exists:
            raise AppError("USER_NOT_FOUND", detail=f"User {uid} not found")

        sub = (user_doc.to_dict() or {}).get("subscription", {})
        if sub.get("plan") != "pro":
            raise AppError("NOT_SUBSCRIBED", detail="User is not a Pro subscriber")

        started_at = sub.get("started_at")
        if not started_at:
            raise AppError("INVALID_SUBSCRIPTION_DATA", detail="No subscription start date found")
        if hasattr(started_at, "timestamp"):
            started_dt = datetime.fromtimestamp(started_at.timestamp(), tz=timezone.utc)
        else:
            started_dt = started_at

        # 2. 일할 계산 — 결제 당일이 1일차다.
        now = datetime.now(timezone.utc)
        used_days = min(PRO_PERIOD_DAYS, (now - started_dt).days + 1)
        remaining_days = PRO_PERIOD_DAYS - used_days
        refund_amount_krw = round(PRO_PRICE_KRW * remaining_days / PRO_PERIOD_DAYS)

        # 3. 잔여기간을 환불하므로 혜택도 여기서 끊는다.
        user_ref.update({
            "subscription.plan": "free",
            "subscription.expires_at": now,
            "subscription.canceled_at": firestore.SERVER_TIMESTAMP,
            "subscription.auto_renew": False,
        })

        # 4. 환불 기록 생성
        refund_ref = self.db.collection("refunds").document()
        refund_ref.set({
            "refund_id": refund_ref.id,
            "uid": uid,
            "product_id": "pro_monthly",
            "refund_amount_krw": refund_amount_krw,
            "used_days": used_days,
            "remaining_days": remaining_days,
            "reason": "구독 해지 (잔여기간 일할 환불)",
            "created_at": firestore.SERVER_TIMESTAMP,
        })

        logger.info(
            f"Pro subscription canceled: uid={uid}, used={used_days}d, "
            f"remaining={remaining_days}d, refund={refund_amount_krw}"
        )

        return {
            "canceled": True,
            "cancel_type": "prorated_refund",
            "expires_at": now.isoformat(),
            "used_days": used_days,
            "remaining_days": remaining_days,
            "refund_amount_krw": refund_amount_krw,
            "message": (
                f"구독이 해지되었습니다. 잔여 {remaining_days}일에 대해 "
                f"{refund_amount_krw:,}원이 환불됩니다."
            ),
        }

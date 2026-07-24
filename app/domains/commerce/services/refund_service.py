"""환불 처리 서비스"""
import logging
from datetime import datetime, timezone
from google.cloud import firestore
from app.core.errors import AppError
from app.models.settlement import PRODUCT_MAP
from app.shared.credit_engine import CreditEngine

logger = logging.getLogger(__name__)


class RefundService:
    """젬 구매 환불 처리 (7일 이내 미사용 젬만 환불)"""

    def __init__(self, db: firestore.Client):
        self.db = db
        self.credit_engine = CreditEngine(db)

    async def refund_gem_purchase(self, uid: str, order_id: str, reason: str | None = None) -> dict:
        """
        젬 구매 환불
        - 7일 이내 구매
        - 구매한 젬을 1개도 사용하지 않은 경우에만 환불 가능
        - 환불 후 젬 차감 및 환불 기록 생성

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
            raise AppError("ORDER_NOT_FOUND", f"Order {order_id} not found")

        order_data = order_doc.to_dict()

        # 2. 주문 소유자 검증
        if order_data.get("uid") != uid:
            raise AppError("UNAUTHORIZED_ORDER", "Order does not belong to user")

        # 3. 주문 상태 확인
        if order_data.get("status") != "confirmed":
            raise AppError("ORDER_NOT_CONFIRMED", "Only confirmed orders can be refunded")

        # 4. 이미 환불된 주문인지 확인
        if order_data.get("refunded"):
            raise AppError("ALREADY_REFUNDED", "Order already refunded")

        # 5. 구매 일자 확인 (7일 이내)
        confirmed_at = order_data.get("confirmed_at")
        if not confirmed_at:
            raise AppError("INVALID_ORDER_DATA", "Order has no confirmation timestamp")

        now = datetime.now(timezone.utc)
        # Firestore Timestamp를 datetime으로 변환
        if hasattr(confirmed_at, "timestamp"):
            confirmed_dt = datetime.fromtimestamp(confirmed_at.timestamp(), tz=timezone.utc)
        else:
            confirmed_dt = confirmed_at

        days_since_purchase = (now - confirmed_dt).total_seconds() / 86400
        if days_since_purchase > 7:
            raise AppError("REFUND_PERIOD_EXPIRED", f"Refund period expired ({int(days_since_purchase)} days since purchase)")

        # 6. 상품 정보 조회
        product_id = order_data.get("product_id")
        product = PRODUCT_MAP.get(product_id)
        if not product:
            raise AppError("INVALID_PRODUCT", f"Product {product_id} not found")

        gem_amount = product.get("gem_amount", 0)
        refund_amount_krw = product.get("price_krw", 0)

        # 7. 사용자 잔액 확인 (환불할 젬이 남아있는지)
        wallet_ref = self.db.collection("users").document(uid).collection("credits").document("wallet")
        wallet_doc = wallet_ref.get()
        wallet = wallet_doc.to_dict() if wallet_doc.exists else {}
        current_gem = wallet.get("gem", 0)

        if current_gem < gem_amount:
            raise AppError(
                "INSUFFICIENT_GEM_FOR_REFUND",
                f"Cannot refund: purchased {gem_amount} gems but only {current_gem} gems remaining (some gems were used)"
            )

        # 8. 구매 이후 젬 사용 이력 확인 (트랜잭션 기록 검사)
        # 구매 시점 이후 젬 차감 트랜잭션이 있는지 확인
        tx_query = (
            self.db.collection("users").document(uid)
            .collection("credits").document("transactions").collection("gem")
            .where("created_at", ">", confirmed_at)
            .where("amount", "<", 0)  # 젬 차감 (음수)
            .limit(1)
        )
        used_gem_txs = list(tx_query.stream())

        if used_gem_txs:
            raise AppError("GEM_ALREADY_USED", "Cannot refund: gems have been used after purchase")

        # 9. 젬 차감
        self.credit_engine.apply_gem(
            uid=uid,
            amount=-gem_amount,
            tx_type="refund",
            description=f"환불: {product['label']} (주문 {order_id})",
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
            "gem_deducted": gem_amount,
            "reason": reason or "고객 요청",
            "created_at": firestore.SERVER_TIMESTAMP,
        })

        # 12. 최종 잔액 조회
        wallet_doc = wallet_ref.get()
        wallet = wallet_doc.to_dict() if wallet_doc.exists else {}
        final_gem_balance = wallet.get("gem", 0)

        logger.info(f"Gem refund completed: uid={uid}, order_id={order_id}, gem={gem_amount}, krw={refund_amount_krw}")

        return {
            "refunded": True,
            "refund_amount_krw": refund_amount_krw,
            "gem_deducted": gem_amount,
            "gem_balance": final_gem_balance,
            "message": f"{refund_amount_krw:,}원 환불이 완료되었습니다. (젬 {gem_amount}개 차감)",
        }


class SubscriptionService:
    """Pro 구독 관리"""

    def __init__(self, db: firestore.Client):
        self.db = db

    async def cancel_subscription(self, uid: str, subscription_id: str | None = None) -> dict:
        """
        Pro 구독 해지
        - 지급한 재화 종류가 다양하여 미사용분 금액 환산 어려움
        - 익월부터 자동 갱신 중단 (당월 혜택은 유지)

        Returns:
            {
                "canceled": bool,
                "cancel_type": "next_billing",
                "expires_at": str | None,
                "message": str
            }
        """
        # 1. 사용자 프로필 조회
        user_ref = self.db.collection("users").document(uid)
        user_doc = user_ref.get()

        if not user_doc.exists:
            raise AppError("USER_NOT_FOUND", f"User {uid} not found")

        user_data = user_doc.to_dict()

        # 2. 구독 상태 확인
        if not user_data.get("is_pro"):
            raise AppError("NOT_SUBSCRIBED", "User is not a Pro subscriber")

        pro_until = user_data.get("pro_until")
        if not pro_until:
            raise AppError("INVALID_SUBSCRIPTION_DATA", "No subscription expiration date found")

        # 3. 자동 갱신 비활성화 (익월 해지)
        # pro_until은 이미 설정된 만료일이므로, 자동 갱신만 중단
        # (실제 구현에서는 결제 플랫폼별로 recurring billing 취소 API 호출 필요)

        user_ref.update({
            "pro_auto_renew": False,  # 자동 갱신 비활성화
            "pro_canceled_at": firestore.SERVER_TIMESTAMP,
        })

        # 4. 만료일 변환
        if hasattr(pro_until, "timestamp"):
            expires_dt = datetime.fromtimestamp(pro_until.timestamp(), tz=timezone.utc)
        else:
            expires_dt = pro_until

        expires_at_str = expires_dt.isoformat()

        logger.info(f"Pro subscription canceled (next billing): uid={uid}, expires_at={expires_at_str}")

        return {
            "canceled": True,
            "cancel_type": "next_billing",
            "expires_at": expires_at_str,
            "message": f"구독이 해지되었습니다. {expires_at_str[:10]}까지 Pro 혜택이 유지됩니다.",
        }

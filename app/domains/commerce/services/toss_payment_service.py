"""토스페이먼츠 결제 처리 서비스 (chofam billing API 사용)"""
import httpx
import logging
from google.cloud import firestore
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.settlement import PRODUCT_MAP
from app.shared.credit_engine import CreditEngine

logger = logging.getLogger(__name__)
settings = get_settings()


class TossPaymentService:
    """토스페이먼츠 웹 결제 처리 (chofam billing API를 통한 간접 호출)"""

    def __init__(self, db: firestore.Client):
        self.db = db
        self.credit_engine = CreditEngine(db)
        # chofam billing API URL (기본값: cho-fam.web.app)
        self.billing_api_url = settings.billing_api_url
        self.billing_api_key = settings.billing_api_key

        if not self.billing_api_key:
            logger.warning("BILLING_API_KEY not configured")

    async def prepare_payment(self, uid: str, product_id: str) -> dict:
        """
        결제 준비: 주문 ID 생성 및 금액 검증
        비회원도 접근 가능 (uid가 'guest_'로 시작하면 비회원)

        Returns:
            {
                "order_id": str,
                "product_id": str,
                "amount": int,
                "order_name": str,
                "customer_email": str | None,
                "customer_name": str | None
            }
        """
        # 상품 검증
        product = PRODUCT_MAP.get(product_id)
        if not product:
            raise AppError("INVALID_PRODUCT", f"Unknown product_id: {product_id}")

        # Pro 구독은 현재 토스 결제 미지원 (추후 정기결제 API 연동 시 활성화)
        if product.get("type") == "subscription":
            raise AppError("SUBSCRIPTION_NOT_SUPPORTED_WEB", "Pro subscription is not available for web payment yet")

        # 주문 ID 생성 (UUID 기반, 토스 요구사항: 6~64자)
        import uuid
        order_id = f"toss_{uid[:8]}_{uuid.uuid4().hex[:20]}"

        # 주문 정보 Firestore에 저장 (결제 승인 시 검증용)
        is_guest = uid.startswith("guest_")
        order_ref = self.db.collection("toss_orders").document(order_id)
        order_ref.set({
            "order_id": order_id,
            "uid": uid,
            "product_id": product_id,
            "amount": product["price_krw"],
            "status": "pending",
            "is_guest": is_guest,
            "created_at": firestore.SERVER_TIMESTAMP,
        })

        # 비회원의 경우 사용자 정보 조회 생략
        customer_email = None
        customer_name = None
        if not is_guest:
            user_doc = self.db.collection("users").document(uid).get()
            user_data = user_doc.to_dict() if user_doc.exists else {}
            customer_email = user_data.get("email")
            customer_name = user_data.get("display_name")

        return {
            "order_id": order_id,
            "product_id": product_id,
            "amount": product["price_krw"],
            "order_name": product["label"],
            "customer_email": customer_email,
            "customer_name": customer_name,
        }

    async def confirm_payment(self, uid: str, order_id: str, payment_key: str, amount: int) -> dict:
        """
        결제 승인: chofam billing API 호출 → 검증 → 젬 지급

        Returns:
            {
                "product_id": str,
                "gem_balance": int,
                "message": str
            }
        """
        # 1. 주문 정보 조회
        order_ref = self.db.collection("toss_orders").document(order_id)
        order_doc = order_ref.get()

        if not order_doc.exists:
            raise AppError("ORDER_NOT_FOUND", f"Order {order_id} not found")

        order_data = order_doc.to_dict()

        # 2. 주문 소유자 검증 (비회원 주문인 경우 uid 검증 생략)
        order_uid = order_data.get("uid")
        is_guest_order = order_data.get("is_guest", False)

        if is_guest_order:
            # 비회원 주문인 경우: 로그인한 사용자만 confirm 가능
            # guest UID를 실제 uid로 교체
            order_ref.update({"uid": uid, "is_guest": False, "confirmed_by_uid": uid})
        elif order_uid != uid:
            raise AppError("UNAUTHORIZED_ORDER", "Order does not belong to user")

        # 3. 중복 결제 방지
        if order_data.get("status") == "confirmed":
            raise AppError("DUPLICATE_ORDER", "Order already confirmed")

        # 4. 금액 검증
        if order_data.get("amount") != amount:
            raise AppError("AMOUNT_MISMATCH", f"Amount mismatch: expected {order_data.get('amount')}, got {amount}")

        # 5. chofam billing API 호출 (토스 결제 승인 프록시)
        try:
            toss_response = await self._call_billing_confirm_api(payment_key, order_id, amount)
        except Exception as e:
            logger.error(f"Billing API call failed: {e}")
            raise AppError("PAYMENT_VERIFICATION_FAILED", f"Billing API error: {str(e)}")

        # 6. 토스 응답 검증
        if toss_response.get("status") not in ("DONE", "SUCCESS"):
            raise AppError("PAYMENT_NOT_APPROVED", f"Payment status: {toss_response.get('status')}")

        # 7. 상품 정보 조회
        product_id = order_data["product_id"]
        product = PRODUCT_MAP.get(product_id)
        if not product:
            raise AppError("INVALID_PRODUCT", f"Product {product_id} not found in catalog")

        # 8. 주문 상태 업데이트 (confirmed) — 중복 지급 방지
        try:
            order_ref.update({
                "status": "confirmed",
                "payment_key": payment_key,
                "confirmed_at": firestore.SERVER_TIMESTAMP,
                "toss_response": toss_response,
            })
        except Exception:
            # 이미 confirmed 상태면 중복 요청
            current = order_ref.get().to_dict()
            if current.get("status") == "confirmed":
                raise AppError("DUPLICATE_ORDER", "Order already confirmed")
            raise

        # 9. 젬 지급
        gem_amount = product["gem_amount"]
        price_krw = product["price_krw"]

        self.credit_engine.apply_gem(
            uid=uid,
            amount=gem_amount,
            tx_type="toss_payment",
            description=f"토스 결제: {product['label']}",
            rate_krw=price_krw / gem_amount if gem_amount > 0 else 0,
        )

        # 10. 잔액 조회
        wallet_doc = self.db.collection("users").document(uid).collection("credits").document("wallet").get()
        wallet = wallet_doc.to_dict() if wallet_doc.exists else {}
        gem_balance = wallet.get("gem", 0)

        logger.info(f"Toss payment confirmed: uid={uid}, order_id={order_id}, product_id={product_id}, gem={gem_amount}")

        return {
            "product_id": product_id,
            "gem_balance": gem_balance,
            "message": f"{product['label']} 구매가 완료되었습니다!",
        }

    async def _call_billing_confirm_api(self, payment_key: str, order_id: str, amount: int) -> dict:
        """
        chofam billing API 호출 (토스 결제 승인 프록시)

        POST /api/billing/confirm
        Headers:
          - X-API-Key: {BILLING_API_KEY}
          - X-API-Source: liv-ay
        Body: { paymentKey, orderId, amount }
        """
        if not self.billing_api_key:
            raise AppError("BILLING_NOT_CONFIGURED", "Billing API key not configured")

        url = f"{self.billing_api_url}/billing/confirm"
        headers = {
            "X-API-Key": self.billing_api_key,
            "X-API-Source": "liv-ay",
            "Content-Type": "application/json",
        }
        payload = {
            "paymentKey": payment_key,
            "orderId": order_id,
            "amount": amount,
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(url, json=payload, headers=headers, timeout=30.0)

            if response.status_code != 200:
                error_data = response.json() if response.text else {}
                error_msg = error_data.get("error", "Unknown error")
                logger.error(f"Billing API error: {response.status_code} - {error_msg}")
                raise AppError("BILLING_API_ERROR", f"Billing API returned {response.status_code}: {error_msg}")

            result = response.json()
            if not result.get("ok"):
                error_msg = result.get("error", "Unknown error")
                raise AppError("BILLING_API_ERROR", f"Billing API error: {error_msg}")

            # chofam billing API 응답 형식: { ok: true, paymentKey, orderId, status, ... }
            return {
                "paymentKey": result.get("paymentKey"),
                "orderId": result.get("orderId"),
                "status": result.get("status"),
                "totalAmount": result.get("totalAmount"),
                "approvedAt": result.get("approvedAt"),
            }

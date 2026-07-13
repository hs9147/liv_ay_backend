"""
정산 서비스
- 크리에이터 수익 분배 (콘텐츠 소비 시 자동 호출)
- 콘텐츠 점수 순위별 수익률 자동 계산
- 현금화 처리 (원천징수 자동 계산)
- 원천징수 로그 (보고서용)
"""
import uuid
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.models.settlement import (
    RevenueRate, PLATFORM_FEE_RATE, PAYMENT_FEE_RATE, MIN_CASHOUT_CASH,
    CASHOUT_FEE_RATE, WithholdingRate, SettlementStatus, PRODUCT_MAP, PRODUCTS,
)
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SettlementService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)

    # ── 수익 분배 (보석 소모 시 자동 호출) ────────────────
    def distribute_revenue(
        self,
        content_id: str,
        consumer_uid: str,
        gems_consumed: float,
    ) -> None:
        """
        크리에이터 수익 분배
        수익 = 보석시세(cash_rate_krw) × 보석수량 × 분배비율
        - 보석시세는 수수료·AI비용 차감 후 산출 (compute_daily_cash_rate)
        - 프로 크리에이터만 수익 적립
        """
        if gems_consumed <= 0:
            return

        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            return

        priv_data = priv_doc.to_dict()
        author_uid = priv_data.get("author_uid")
        if not author_uid:
            return

        author_doc = self.db.collection("users").document(author_uid).get()
        if not author_doc.exists:
            return
        if author_doc.to_dict().get("creator_grade", {}).get("grade") != "pro_creator":
            return

        revenue_rate = self._get_revenue_rate(content_id)

        rate_doc = self.db.collection("platform_stats").document("cash_rate").get()
        cash_rate_krw = rate_doc.to_dict().get("cash_rate_krw", 0.0) if rate_doc.exists else 0.0
        if cash_rate_krw <= 0:
            return

        revenue_cash = int(cash_rate_krw * gems_consumed * (revenue_rate / 100))
        if revenue_cash <= 0:
            return

        try:
            self.credit.apply_cash(
                uid=author_uid,
                amount=revenue_cash,
                tx_type=TransactionType.CREATOR_REVENUE,
                content_id=content_id,
                consumer_uid=consumer_uid,
            )
        except Exception as e:
            logger.error(f"Revenue distribution failed: {e}")
            return

        self._log_revenue(
            content_id=content_id,
            author_uid=author_uid,
            consumer_uid=consumer_uid,
            gems_consumed=gems_consumed,
            cash_rate_krw=cash_rate_krw,
            revenue_rate=revenue_rate,
            revenue_cash=revenue_cash,
        )

        self.db.collection("contents_private").document(content_id).update({
            "total_gems_consumed": priv_data.get("total_gems_consumed", 0) + gems_consumed,
            "total_revenue_cash":  priv_data.get("total_revenue_cash", 0) + revenue_cash,
        })

        logger.info(f"Revenue: {revenue_cash} cash to {author_uid} from {content_id}")

    # ── 수익률 계산 ─────────────────────────────────────────
    def _get_revenue_rate(self, content_id: str) -> int:
        """
        콘텐츠 점수 순위 기반 수익률 반환
        등급 해금 조건: TOP3(프로 100명↑), TOP20(20명↑), TOP100(3명↑)
        """
        try:
            pub_doc = self.db.collection("contents_public").document(content_id).get()
            if not pub_doc.exists:
                return RevenueRate.BASE

            # 프로 크리에이터 수 확인
            pro_docs = self.db.collection("users").where(
                filter=FieldFilter("creator_grade.grade", "==", "pro_creator")
            ).get()
            pro_count = len(pro_docs)

            # 전체 순위 계산 (발행된 콘텐츠 중)
            all_docs = (
                self.db.collection("contents_public")
                .where(filter=FieldFilter("is_published", "==", True))
                .where(filter=FieldFilter("is_deleted", "==", False))
                .get()
            )

            scores = []
            for doc in all_docs:
                d = doc.to_dict()
                score = self._calc_content_score(d)
                scores.append((doc.id, score))

            scores.sort(key=lambda x: x[1], reverse=True)
            rank = next((i + 1 for i, (cid, _) in enumerate(scores) if cid == content_id), None)

            if rank is None:
                return RevenueRate.BASE
            if rank <= 3 and pro_count >= 100:
                return RevenueRate.TOP3
            if rank <= 20 and pro_count >= 20:
                return RevenueRate.TOP20
            if rank <= 100 and pro_count >= 3:
                return RevenueRate.TOP100
            return RevenueRate.BASE

        except Exception as e:
            logger.warning(f"Revenue rate calculation failed: {e}")
            return RevenueRate.BASE

    def _calc_content_score(self, pub_data: dict) -> float:
        """
        콘텐츠 점수 산출식
        (별점 × log(고유유저)) + (플레이 × 0.05) + (24시간 플레이 × 0.1)
        """
        import math
        avg_rating = pub_data.get("avg_rating", 0.0)
        unique_users = max(pub_data.get("unique_user_count", 0), 1)
        play_count = pub_data.get("play_count", 0)
        plays_24h = pub_data.get("plays_24h", 0)

        return (
            avg_rating * math.log(unique_users)
            + play_count * 0.05
            + plays_24h * 0.1
        )

    # ── 수익 조회 ───────────────────────────────────────────
    def get_revenue_summary(self, uid: str) -> dict:
        """크리에이터 수익 요약"""
        user_doc = self.db.collection("users").document(uid).get()
        if not user_doc.exists:
            raise AppError("USER_NOT_FOUND")

        user_data = user_doc.to_dict()
        plan = user_data.get("creator_grade", {}).get("grade", "player")
        if plan != "pro_creator":
            raise AppPermissionError("PRO_CREATOR_ONLY")

        # 수익 기록 집계 (캐시 기반, 1캐시=1원)
        records = (
            self.db.collection("revenue")
            .document(uid)
            .collection("records")
            .get()
        )

        total = 0
        cashable = 0

        cutoff = _now() - timedelta(days=14)
        for r in records:
            d = r.to_dict()
            earned = d.get("revenue_cash", 0)
            total += earned
            created_at = d.get("created_at")
            if created_at is not None:
                if hasattr(created_at, 'replace'):
                    ts = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
                else:
                    ts = created_at
                if ts <= cutoff:
                    cashable += earned

        cashout_docs = (
            self.db.collection("cashouts")
            .where(filter=FieldFilter("uid", "==", uid))
            .where(filter=FieldFilter("status", "in", ["confirmed", "paid"]))
            .get()
        )
        cashed_out = sum(d.to_dict().get("cash_amount", 0) for d in cashout_docs)
        cashable = max(0, cashable - cashed_out)

        best_rate, best_rank = self._get_best_rank(uid)

        fee_pct = CASHOUT_FEE_RATE * 100
        return {
            "total_revenue_cash": total,
            "cashable_cash": cashable,
            "pending_cash": total - cashable,
            "revenue_rate": best_rate,
            "rank": best_rank,
            "next_rank_threshold": self._next_rank_threshold(best_rank),
            "cashout_fee_info": f"환금 시 원천징수 {fee_pct:.1f}% 차감 (최소 {MIN_CASHOUT_CASH:,}캐시)",
        }

    def _get_best_rank(self, uid: str) -> tuple[int, Optional[int]]:
        """작가의 최고 순위 콘텐츠 수익률 반환"""
        try:
            my_contents = (
                self.db.collection("contents_public")
                .where(filter=FieldFilter("author_uid", "==", uid))
                .where(filter=FieldFilter("is_published", "==", True))
                .get()
            )
            best_rate = RevenueRate.BASE
            best_rank = None
            for doc in my_contents:
                rate = self._get_revenue_rate(doc.id)
                if rate > best_rate:
                    best_rate = rate
            return best_rate, best_rank
        except Exception:
            return RevenueRate.BASE, None

    def _next_rank_threshold(self, current_rank: Optional[int]) -> Optional[int]:
        if current_rank is None:
            return 100
        if current_rank > 100:
            return 100
        if current_rank > 20:
            return 20
        if current_rank > 3:
            return 3
        return None

    # ── 통장(지급 계좌) 등록 ──────────────────────────────────
    @staticmethod
    def _mask_account(account_number: str) -> str:
        return account_number[:4] + "****" + account_number[-3:]

    def _payout_api(self, path: str, body: dict) -> dict:
        """chofam 토스 지급대행 프록시 호출. 키 미설정이면 PAYOUT_NOT_CONFIGURED."""
        import httpx
        from app.core.config import get_settings

        settings = get_settings()
        if not settings.payout_api_key:
            raise AppError("PAYOUT_NOT_CONFIGURED")

        try:
            resp = httpx.post(
                f"{settings.payout_api_url}{path}",
                headers={"x-api-key": settings.payout_api_key},
                json=body,
                timeout=15.0,
            )
        except Exception as e:
            raise AppError("TOSS_PAYOUT_FAILED", reason=str(e))

        data = {}
        try:
            data = resp.json()
        except Exception:
            pass
        if resp.status_code == 503 and data.get("error") == "payout_not_configured":
            raise AppError("PAYOUT_NOT_CONFIGURED")
        if resp.status_code != 200 or not data.get("ok"):
            raise AppError("TOSS_PAYOUT_FAILED", reason=data.get("error") or f"http_{resp.status_code}")
        return data

    def register_payout_account(self, uid: str, req) -> dict:
        """지급 계좌 등록/변경 (프로 크리에이터만). 현금화는 등록된 계좌로 즉시 입금된다.
        토스 지급대행 셀러 등록이 성공해야만 계좌를 저장한다."""
        user_doc = self.db.collection("users").document(uid).get()
        if not user_doc.exists:
            raise AppError("USER_NOT_FOUND")
        if user_doc.to_dict().get("creator_grade", {}).get("grade") != "pro_creator":
            raise AppPermissionError("PRO_CREATOR_ONLY")

        try:
            seller = self._payout_api("/sellers", {
                "refSellerId": uid,
                "bankCode": req.bank_code,
                "accountNumber": req.account_number,
                "holderName": req.account_holder,
            })
        except AppError as e:
            if e.code == "PAYOUT_NOT_CONFIGURED":
                raise
            raise AppError("TOSS_SELLER_REGISTRATION_FAILED", reason=e.params.get("reason", ""))

        self.db.collection("users").document(uid).update({
            "payout_account": {
                "bank_code": req.bank_code,
                "account_number": req.account_number,
                "account_holder": req.account_holder,
                "resident_number_last": req.resident_number_last,  # 원천징수용
                "toss_seller_id": seller.get("sellerId", ""),
                "toss_seller_status": seller.get("status", ""),
                "registered_at": _now(),
            }
        })
        return {
            "registered": True,
            "bank_code": req.bank_code,
            "account_number": self._mask_account(req.account_number),
            "account_holder": req.account_holder,
        }

    def get_payout_account(self, uid: str) -> dict:
        """등록된 지급 계좌 조회 (계좌번호는 마스킹)."""
        user_doc = self.db.collection("users").document(uid).get()
        account = (user_doc.to_dict() or {}).get("payout_account") if user_doc.exists else None
        if not account:
            return {"registered": False}
        return {
            "registered": True,
            "bank_code": account.get("bank_code", ""),
            "account_number": self._mask_account(account.get("account_number", "")),
            "account_holder": account.get("account_holder", ""),
        }

    # ── 현금화 처리 ──────────────────────────────────────────
    def request_cashout(self, uid: str, req) -> dict:
        """
        현금화 — 토스 지급대행으로 등록 계좌에 실입금
        - 프로 크리에이터만 가능, 사전에 등록된 지급 계좌(토스 셀러) 필요
        - 캐시:원 = 1:1, 환금 수수료 3.3% (원천징수), 최소 10,000캐시
        - EXPRESS(영업일 08~15시 KST)면 즉시 입금(paid), 시간창 밖이면
          다음 영업일 예약(SCHEDULED → confirmed)
        - 지급 요청 실패 시 차감한 캐시를 자동 환불(CASHOUT_REFUND)
        """
        user_doc = self.db.collection("users").document(uid).get()
        if not user_doc.exists:
            raise AppError("USER_NOT_FOUND")

        user_data = user_doc.to_dict()
        if user_data.get("creator_grade", {}).get("grade") != "pro_creator":
            raise AppPermissionError("PRO_CREATOR_ONLY")

        account = user_data.get("payout_account")
        if not account:
            raise AppError("PAYOUT_ACCOUNT_NOT_REGISTERED")

        # 구버전(셀러 미등록) 계좌면 차감 전에 즉석 셀러 등록 후 저장
        seller_id = account.get("toss_seller_id", "")
        if not seller_id:
            seller = self._payout_api("/sellers", {
                "refSellerId": uid,
                "bankCode": account.get("bank_code", ""),
                "accountNumber": account.get("account_number", ""),
                "holderName": account.get("account_holder", ""),
            })
            seller_id = seller.get("sellerId", "")
            self.db.collection("users").document(uid).update({
                "payout_account.toss_seller_id": seller_id,
                "payout_account.toss_seller_status": seller.get("status", ""),
            })

        summary = self.get_revenue_summary(uid)
        if summary["cashable_cash"] < req.cash_amount:
            raise AppError("CASHOUT_INSUFFICIENT_CASH", balance=summary["cashable_cash"])

        if req.cash_amount < MIN_CASHOUT_CASH:
            raise AppError("CASHOUT_BELOW_MINIMUM", min_cash=MIN_CASHOUT_CASH)

        # 캐시 = 원 (1:1), 원천징수 3.3%
        krw = req.cash_amount
        tax = int(krw * CASHOUT_FEE_RATE)
        net = krw - tax

        cashout_id = str(uuid.uuid4())

        # 캐시 차감
        try:
            self.credit.apply_cash(
                uid=uid,
                amount=-req.cash_amount,
                tx_type=TransactionType.CREATOR_REVENUE,
            )
        except Exception as e:
            raise AppError("CASH_DEDUCTION_FAILED", reason=str(e))

        # 토스 지급 요청 — 실패 시 차감분 환불 후 에러 전파.
        # (credit_guard.charge는 coin/gem 전용 + async 컨텍스트라 여기선 국소 처리)
        try:
            payout = self._payout_api("/request", {
                "refPayoutId": cashout_id,
                "sellerId": seller_id,
                "amount": net,
                "description": "Liv-ay 크리에이터 정산",
            })
        except BaseException:
            try:
                self.credit.apply_cash(
                    uid=uid,
                    amount=req.cash_amount,
                    tx_type=TransactionType.CASHOUT_REFUND,
                )
            except Exception as refund_err:
                logger.error(f"Cashout refund failed: uid={uid}, {req.cash_amount} cash, {refund_err}")
            raise

        schedule_type = payout.get("scheduleType", "EXPRESS")
        payout_date = payout.get("payoutDate")
        is_express = schedule_type == "EXPRESS"
        now = _now()

        self.db.collection("cashouts").document(cashout_id).set({
            "cashout_id": cashout_id,
            "uid": uid,
            "cash_amount": req.cash_amount,
            "krw_amount": krw,
            "withholding_tax": tax,
            "net_amount": net,
            "status": (SettlementStatus.PAID if is_express else SettlementStatus.CONFIRMED).value,
            "bank_code": account.get("bank_code", ""),
            "account_number": self._mask_account(account.get("account_number", "")),
            "account_holder": account.get("account_holder", ""),
            "toss_payout_id": payout.get("payoutId", ""),
            "schedule_type": schedule_type,
            "scheduled_payout_date": payout_date,
            "created_at": now,
            "paid_at": now if is_express else None,
        })

        self._log_withholding(uid, cashout_id, krw, tax, now)

        if is_express:
            message = f"정산 완료. 실수령액 {net:,}원(수수료 3.3% {tax:,}원 차감)이 등록 계좌로 즉시 입금됩니다."
        else:
            message = f"정산 예약 완료. 실수령액 {net:,}원(수수료 3.3% {tax:,}원 차감)이 {payout_date} 등록 계좌로 입금됩니다."

        logger.info(
            f"Cashout({schedule_type}): {cashout_id}, uid={uid}, {req.cash_amount} cash, net={net} KRW"
        )
        return {
            "cashout_id": cashout_id,
            "cash_amount": req.cash_amount,
            "krw_amount": krw,
            "withholding_tax": tax,
            "net_amount": net,
            "schedule_type": schedule_type,
            "payout_date": payout_date,
            "message": message,
        }

    # ── 거래 내역 조회 ────────────────────────────────────────
    def get_transactions(self, uid: str, page: int = 1, size: int = 20, currency: str = None) -> dict:
        query = (
            self.db.collection("transactions")
            .where(filter=FieldFilter("uid", "==", uid))
            .order_by("created_at", direction="DESCENDING")
        )
        docs = query.get()

        if currency:
            docs = [d for d in docs if d.to_dict().get("currency") == currency]

        total = len(docs)
        start = (page - 1) * size
        items = [d.to_dict() for d in docs[start:start + size]]
        return {"items": items, "total": total, "page": page, "size": size}

    # ── 로그 헬퍼 ─────────────────────────────────────────────
    def _log_revenue(self, **kwargs) -> None:
        """수익 기록 저장"""
        try:
            record_id = str(uuid.uuid4())
            author_uid = kwargs.get("author_uid")
            self.db.collection("revenue").document(author_uid).collection("records").document(record_id).set({
                "record_id": record_id,
                "created_at": _now(),
                **{k: v for k, v in kwargs.items()},
            })
        except Exception as e:
            logger.error(f"Revenue log failed: {e}")

    def _log_withholding(
        self, uid: str, cashout_id: str, krw: int, tax: int, ts: datetime
    ) -> None:
        """원천징수 로그 (세금 보고서용)"""
        try:
            self.db.collection("withholding_logs").document(cashout_id).set({
                "cashout_id": cashout_id,
                "uid": uid,
                "krw_amount": krw,
                "withholding_tax": tax,
                "withholding_rate": WithholdingRate.DOMESTIC,
                "created_at": ts,
            })
        except Exception as e:
            logger.error(f"Withholding log failed: {e}")

    # ── 캐시 시세 ─────────────────────────────────────────────

    def get_cash_rate(self, uid: str) -> dict:
        """캐시 시세 및 예상 로열티 조회 (프로 크리에이터만)"""
        user_doc = self.db.collection("users").document(uid).get()
        if not user_doc.exists or user_doc.to_dict().get("creator_grade", {}).get("grade") != "pro_creator":
            raise AppPermissionError("PRO_CREATOR_ONLY")

        rate_doc = self.db.collection("platform_stats").document("cash_rate").get()
        if rate_doc.exists:
            rate_data = rate_doc.to_dict()
        else:
            # 스케줄러가 아직 시세를 만든 적이 없으면(문서 부재) 즉석 계산으로 폴백.
            # 이전에는 CASH_RATE_NOT_AVAILABLE 에러로 대시보드 시세 카드가 항상 실패했다.
            rate_data = self.compute_daily_cash_rate()
        cash_rate_krw = rate_data.get("cash_rate_krw", 0.0)

        revenue_rate, _ = self._get_best_rank(uid)
        expected_royalty = round(cash_rate_krw * (revenue_rate / 100), 4)

        return {
            "cash_rate_krw": cash_rate_krw,
            "revenue_rate": revenue_rate,
            "expected_royalty_krw": expected_royalty,
            "date": rate_data.get("date", ""),
            "updated_at": rate_data.get("updated_at", ""),
        }

    def compute_daily_cash_rate(self) -> dict:
        """
        캐시 시세 계산 및 저장 — 매일 자정 호출
        캐시 시세 = (결제 수수료 제외 전체 보석 판매 금액 - AI/서버 비용) / 전체 판매 보석 수
        """
        gem_product_ids = {p["product_id"] for p in PRODUCTS if p.get("gem_amount", 0) > 0}

        # 1. 전체 보석 구매 내역
        total_gems_sold = 0
        total_sales_gross_krw = 0.0
        for doc in self.db.collection("purchases").stream():
            d = doc.to_dict()
            pid = d.get("product_id", "")
            if pid not in gem_product_ids:
                continue
            total_sales_gross_krw += d.get("price_krw", 0)
            total_gems_sold += PRODUCT_MAP.get(pid, {}).get("gem_amount", 0)

        net_sales_krw = total_sales_gross_krw * (1 - PAYMENT_FEE_RATE)

        # 2. 전체 AI/서버 비용 (server_budget 일별 집계)
        total_cost_krw = sum(
            d.to_dict().get("total_cost_krw", 0.0)
            for d in self.db.collection("server_budget").stream()
        )

        # 3. 시세 산출
        cash_rate = max(0.0, (net_sales_krw - total_cost_krw) / total_gems_sold) if total_gems_sold > 0 else 0.0

        data = {
            "cash_rate_krw": round(cash_rate, 4),
            "total_sales_net_krw": round(net_sales_krw, 2),
            "total_cost_krw": round(total_cost_krw, 2),
            "total_gems_sold": total_gems_sold,
            "date": _now().strftime("%Y-%m-%d"),
            "updated_at": _now().isoformat(),
        }
        self.db.collection("platform_stats").document("cash_rate").set(data)
        logger.info(f"Cash rate updated: {cash_rate:.4f} KRW/gem")
        return data

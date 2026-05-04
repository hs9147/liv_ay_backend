"""
정산 서비스
- 크리에이터 수익 분배 (콘텐츠 소비 시 자동 호출)
- 정산 제외 검사 (동일 IP / 동일 기기·전화번호)
- 콘텐츠 점수 순위별 수익률 자동 계산
- 현금화 처리 (원천징수 자동 계산)
- 원천징수 로그 (보고서용)
"""
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from google.cloud.firestore import Client

from app.models.settlement import (
    RevenueRate, PLATFORM_FEE_RATE, MIN_CASHOUT_COIN,
    WithholdingRate, SettlementStatus, PRODUCT_MAP,
)
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine

logger = logging.getLogger(__name__)

# 코인 → 원화 환산율 (운영 시 조정)
COIN_TO_KRW = 0.1   # 1코인 = 0.1원 (1000코인 = 100원)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SettlementService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)

    # ── 수익 분배 (게임 플레이 시 자동 호출) ───────────────
    def distribute_revenue(
        self,
        content_id: str,
        consumer_uid: str,
        coin_consumed: int,
        coin_type: str,         # "paid" | "free"
        consumer_ip: Optional[str] = None,
        consumer_device_id: Optional[str] = None,
        consumer_phone: Optional[str] = None,
    ) -> None:
        """
        크리에이터 수익 분배
        - 무료 코인 소비는 정산 대상 제외
        - 동일 IP / 기기 / 전화번호는 정산 제외
        - 자기 콘텐츠 소비는 정산 제외
        - 프로 크리에이터만 수익 적립
        """
        if coin_consumed <= 0:
            return

        # 콘텐츠 작가 확인
        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            return

        priv_data = priv_doc.to_dict()
        author_uid = priv_data.get("author_uid")

        if not author_uid or author_uid == consumer_uid:
            # 자기 콘텐츠 소비 제외
            return

        # 작가가 프로 크리에이터인지 확인
        author_doc = self.db.collection("users").document(author_uid).get()
        if not author_doc.exists:
            return
        author_data = author_doc.to_dict()

        plan = author_data.get("subscription", {}).get("plan", "free")
        if plan != "pro":
            # 프로 등급만 수익 정산
            return

        # 무료 코인 제외
        if coin_type == "free":
            self._log_revenue(
                content_id=content_id,
                author_uid=author_uid,
                consumer_uid=consumer_uid,
                consumer_ip=consumer_ip,
                consumer_device_id=consumer_device_id,
                coin_consumed=coin_consumed,
                coin_type=coin_type,
                revenue_rate=0,
                revenue_coin=0,
                is_excluded=True,
                exclude_reason="free_coin",
            )
            return

        # 정산 제외 검사
        exclude_reason = self._check_exclusion(
            author_data=author_data,
            consumer_uid=consumer_uid,
            consumer_ip=consumer_ip,
            consumer_device_id=consumer_device_id,
            consumer_phone=consumer_phone,
        )

        if exclude_reason:
            self._log_revenue(
                content_id=content_id,
                author_uid=author_uid,
                consumer_uid=consumer_uid,
                consumer_ip=consumer_ip,
                consumer_device_id=consumer_device_id,
                coin_consumed=coin_consumed,
                coin_type=coin_type,
                revenue_rate=0,
                revenue_coin=0,
                is_excluded=True,
                exclude_reason=exclude_reason,
            )
            logger.info(f"Revenue excluded: {exclude_reason}, content={content_id}")
            return

        # 수익률 계산 (콘텐츠 점수 순위 기반)
        revenue_rate = self._get_revenue_rate(content_id)

        # 수익 코인 계산: (소비 코인 × 수익률) × (1 - 플랫폼 수수료)
        gross = coin_consumed * (revenue_rate / 100)
        net_coin = int(gross * (1 - PLATFORM_FEE_RATE))

        if net_coin <= 0:
            return

        # 크리에이터 코인 지급
        try:
            tx = self.credit._apply_coin(
                self.db.transaction(),
                uid=author_uid,
                amount=net_coin,
                tx_type=TransactionType.CREATOR_REVENUE,
                content_id=content_id,
                consumer_uid=consumer_uid,
            )
        except Exception as e:
            logger.error(f"Revenue distribution failed: {e}")
            return

        # 수익 기록
        self._log_revenue(
            content_id=content_id,
            author_uid=author_uid,
            consumer_uid=consumer_uid,
            consumer_ip=consumer_ip,
            consumer_device_id=consumer_device_id,
            coin_consumed=coin_consumed,
            coin_type=coin_type,
            revenue_rate=revenue_rate,
            revenue_coin=net_coin,
            is_excluded=False,
        )

        # contents_private 누적 통계 업데이트
        self.db.collection("contents_private").document(content_id).update({
            "total_coin_consumed": priv_data.get("total_coin_consumed", 0) + coin_consumed,
            "total_revenue_coin":  priv_data.get("total_revenue_coin", 0) + net_coin,
        })

        logger.info(f"Revenue distributed: {net_coin} coins to {author_uid} from {content_id}")

    # ── 정산 제외 검사 ─────────────────────────────────────
    def _check_exclusion(
        self,
        author_data: dict,
        consumer_uid: str,
        consumer_ip: Optional[str],
        consumer_device_id: Optional[str],
        consumer_phone: Optional[str],
    ) -> Optional[str]:
        """
        정산 제외 조건 검사
        반환: 제외 이유 문자열 or None (정상)
        """
        # 소비자 정보 조회
        consumer_doc = self.db.collection("users").document(consumer_uid).get()
        if not consumer_doc.exists:
            return "consumer_not_found"
        consumer_data = consumer_doc.to_dict()

        # 1. 동일 IP 검사
        if consumer_ip:
            # IP 대역 검사: 같은 /24 서브넷 (예: 192.168.1.x)
            author_ip = author_data.get("last_ip")
            if author_ip and consumer_ip:
                if self._same_ip_subnet(author_ip, consumer_ip):
                    return "same_ip"

        # 2. 동일 전화번호 검사
        author_phone = author_data.get("phone_number")
        c_phone = consumer_phone or consumer_data.get("phone_number")
        if author_phone and c_phone and author_phone == c_phone:
            return "same_phone"

        # 3. 동일 기기 검사
        author_device = author_data.get("device_id")
        c_device = consumer_device_id or consumer_data.get("device_id")
        if author_device and c_device:
            if author_device == c_device:
                return "same_device"
            # unknown_device는 제외 대상 아님
            if author_device == "unknown_device" or c_device == "unknown_device":
                return None

        return None

    def _same_ip_subnet(self, ip1: str, ip2: str) -> bool:
        """같은 /24 서브넷 여부 (/24 = 앞 3 옥텟 비교)"""
        try:
            return ".".join(ip1.split(".")[:3]) == ".".join(ip2.split(".")[:3])
        except Exception:
            return False

    # ── 수익률 계산 ───────────────────────────────────────
    def _get_revenue_rate(self, content_id: str) -> int:
        """
        콘텐츠 점수 순위 기반 수익률 반환
        점수 산출식: (별점 × log(고유유저)) + (플레이 × 0.05) + (24시간 플레이 × 0.1)
        """
        try:
            pub_doc = self.db.collection("contents_public").document(content_id).get()
            if not pub_doc.exists:
                return RevenueRate.BASE

            # 전체 순위 계산 (발행된 콘텐츠 중)
            all_docs = (
                self.db.collection("contents_public")
                .where("is_published", "==", True)
                .where("is_hidden", "==", False)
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
            if rank <= 3:
                return RevenueRate.TOP3
            if rank <= 20:
                return RevenueRate.TOP20
            if rank <= 100:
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

    # ── 수익 조회 ─────────────────────────────────────────
    def get_revenue_summary(self, uid: str) -> dict:
        """크리에이터 수익 요약"""
        user_doc = self.db.collection("users").document(uid).get()
        if not user_doc.exists:
            raise ValueError("User not found")

        user_data = user_doc.to_dict()
        plan = user_data.get("subscription", {}).get("plan", "free")
        if plan != "pro":
            raise PermissionError("Pro subscription required")

        # 수익 기록 집계
        records = (
            self.db.collection("revenue")
            .document(uid)
            .collection("records")
            .get()
        )

        total = 0
        cashable = 0
        excluded = 0

        for r in records:
            d = r.to_dict()
            if d.get("is_excluded"):
                excluded += d.get("coin_consumed", 0)
            else:
                earned = d.get("revenue_coin", 0)
                total += earned
                if d.get("coin_type") == "paid":
                    cashable += earned

        # 이미 현금화한 코인 제외
        cashout_docs = (
            self.db.collection("cashouts")
            .where("uid", "==", uid)
            .where("status", "in", ["confirmed", "paid"])
            .get()
        )
        cashed_out = sum(d.to_dict().get("coin_amount", 0) for d in cashout_docs)
        cashable = max(0, cashable - cashed_out)

        # 현재 콘텐츠 최고 순위
        best_rate, best_rank = self._get_best_rank(uid)

        return {
            "total_revenue_coin": total,
            "cashable_coin": cashable,
            "pending_coin": total - cashable,
            "excluded_coin": excluded,
            "revenue_rate": best_rate,
            "rank": best_rank,
            "next_rank_threshold": self._next_rank_threshold(best_rank),
        }

    def _get_best_rank(self, uid: str) -> tuple[int, Optional[int]]:
        """작가의 최고 순위 콘텐츠 수익률 반환"""
        try:
            my_contents = (
                self.db.collection("contents_public")
                .where("author_uid", "==", uid)
                .where("is_published", "==", True)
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

    # ── 현금화 처리 ───────────────────────────────────────
    def request_cashout(self, uid: str, req) -> dict:
        """
        현금화 신청
        - 프로 크리에이터만 가능
        - 원천징수 자동 계산 (국내 3.3%)
        - 최소 환금액 10,000코인
        """
        user_doc = self.db.collection("users").document(uid).get()
        if not user_doc.exists:
            raise ValueError("User not found")

        user_data = user_doc.to_dict()
        if user_data.get("subscription", {}).get("plan") != "pro":
            raise PermissionError("Pro subscription required")

        summary = self.get_revenue_summary(uid)
        if summary["cashable_coin"] < req.coin_amount:
            raise ValueError(f"Insufficient cashable coins. Available: {summary['cashable_coin']}")

        if req.coin_amount < MIN_CASHOUT_COIN:
            raise ValueError(f"Minimum cashout: {MIN_CASHOUT_COIN} coins")

        # 원화 환산 + 원천징수
        krw = int(req.coin_amount * COIN_TO_KRW)
        tax = int(krw * WithholdingRate.DOMESTIC)
        net = krw - tax

        cashout_id = str(uuid.uuid4())
        now = _now()

        # 계좌번호 마스킹 저장
        masked_account = req.account_number[:4] + "****" + req.account_number[-3:]

        self.db.collection("cashouts").document(cashout_id).set({
            "cashout_id": cashout_id,
            "uid": uid,
            "coin_amount": req.coin_amount,
            "krw_amount": krw,
            "withholding_tax": tax,
            "net_amount": net,
            "status": SettlementStatus.PENDING.value,
            "bank_code": req.bank_code,
            "account_number": masked_account,
            "account_holder": req.account_holder,
            "created_at": now,
            "paid_at": None,
        })

        # 원천징수 로그 (보고서용)
        self._log_withholding(uid, cashout_id, krw, tax, now)

        logger.info(f"Cashout requested: {cashout_id}, uid={uid}, coins={req.coin_amount}, net={net}원")
        return {
            "cashout_id": cashout_id,
            "coin_amount": req.coin_amount,
            "krw_amount": krw,
            "withholding_tax": tax,
            "net_amount": net,
            "message": f"현금화 신청이 완료되었습니다. 실수령액: {net:,}원 (원천징수 {tax:,}원 포함)",
        }

    # ── 거래 내역 조회 ────────────────────────────────────
    def get_transactions(self, uid: str, page: int = 1, size: int = 20, currency: str = None) -> dict:
        query = (
            self.db.collection("transactions")
            .where("uid", "==", uid)
            .order_by("created_at", direction="DESCENDING")
        )
        docs = query.get()

        if currency:
            docs = [d for d in docs if d.to_dict().get("currency") == currency]

        total = len(docs)
        start = (page - 1) * size
        items = [d.to_dict() for d in docs[start:start + size]]
        return {"items": items, "total": total, "page": page, "size": size}

    # ── 로그 헬퍼 ─────────────────────────────────────────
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

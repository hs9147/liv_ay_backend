"""
크레딧 엔진
- 모든 코인/보석 입출금은 이 서비스를 통해 처리
- Firestore 트랜잭션으로 동시성 문제 방지
- 출석 외 보상은 is_reward_eligible=True 계정에만 지급
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid
import logging

from google.cloud.firestore import Client, DocumentReference, Transaction as FSTransaction
from google.cloud import firestore

from app.models.transaction import TransactionType, CurrencyType

logger = logging.getLogger(__name__)

# ── 코인 유효기간 ────────────────────────────────────────
COIN_TTL = {
    TransactionType.DAILY_COIN:           timedelta(hours=24),
    TransactionType.AD_WATCH:             timedelta(hours=24),
    TransactionType.PHONE_VERIFY_REWARD:  None,  # 영구
    TransactionType.FIRST_CONTENT_REWARD: None,  # 영구
    TransactionType.VIRAL_CONTENT_REWARD: None,  # 영구
    TransactionType.CREATOR_REVENUE:      None,  # 영구
    TransactionType.GEM_TO_COIN:          None,  # 영구
}

# ── 보상 지급액 ──────────────────────────────────────────
REWARD_COINS = {
    TransactionType.DAILY_COIN:           50,
    TransactionType.AD_WATCH:             20,
    TransactionType.PHONE_VERIFY_REWARD:  50,
    TransactionType.FIRST_CONTENT_REWARD: 100,
    TransactionType.VIRAL_CONTENT_REWARD: 200,
}

MAX_AD_PER_DAY = 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today_str() -> str:
    return _now().strftime("%Y-%m-%d")


class CreditEngine:
    def __init__(self, db: Client):
        self.db = db

    def _user_ref(self, uid: str):
        return self.db.collection("users").document(uid)

    def _tx_ref(self):
        return self.db.collection("transactions").document(str(uuid.uuid4()))

    def _assert_reward_eligible(self, user_data: dict) -> None:
        """출석 외 보상 지급 자격 검사"""
        if not user_data.get("is_reward_eligible", False):
            raise ValueError("Not eligible: reward is only for first account per device/phone")

    # ── 내부: 코인 증감 ──────────────────────────────────
    @firestore.transactional
    def _apply_coin(
        self,
        transaction: FSTransaction,
        uid: str,
        amount: int,
        tx_type: TransactionType,
        content_id: Optional[str] = None,
        consumer_uid: Optional[str] = None,
    ) -> dict:
        user_ref = self._user_ref(uid)
        snapshot = user_ref.get(transaction=transaction)

        if not snapshot.exists:
            raise ValueError(f"User {uid} not found")

        data = snapshot.to_dict()
        current = data.get("credits", {}).get("coin", 0)
        new_balance = current + amount

        if new_balance < 0:
            raise ValueError("Insufficient coin balance")

        now = _now()
        ttl = COIN_TTL.get(tx_type)
        expires_at = (now + ttl) if ttl else None

        transaction.update(user_ref, {
            "credits.coin": new_balance,
            "updated_at": now,
        })

        tx_ref = self._tx_ref()
        tx_data = {
            "tx_id": tx_ref.id,
            "uid": uid,
            "type": tx_type.value,
            "currency": CurrencyType.COIN.value,
            "amount": amount,
            "balance_after": new_balance,
            "content_id": content_id,
            "consumer_uid": consumer_uid,
            "expires_at": expires_at,
            "created_at": now,
        }
        transaction.set(tx_ref, tx_data)
        return tx_data

    # ── 내부: 보석 증감 ──────────────────────────────────
    @firestore.transactional
    def _apply_gem(
        self,
        transaction: FSTransaction,
        uid: str,
        amount: int,
        tx_type: TransactionType,
        content_id: Optional[str] = None,
    ) -> dict:
        user_ref = self._user_ref(uid)
        snapshot = user_ref.get(transaction=transaction)

        if not snapshot.exists:
            raise ValueError(f"User {uid} not found")

        data = snapshot.to_dict()
        current = data.get("credits", {}).get("gem", 0)
        new_balance = current + amount

        if new_balance < 0:
            raise ValueError("Insufficient gem balance")

        now = _now()
        transaction.update(user_ref, {
            "gem_balance": new_balance,
            "updated_at": now,
        })

        tx_ref = self._tx_ref()
        tx_data = {
            "tx_id": tx_ref.id,
            "uid": uid,
            "type": tx_type.value,
            "currency": CurrencyType.GEM.value,
            "amount": amount,
            "gem_balance": new_balance,
            "content_id": content_id,
            "created_at": now,
        }
        transaction.set(tx_ref, tx_data)
        return tx_data

    # ── 내부: 보석→코인 교환 (단일 트랜잭션) ─────────────
    def _apply_gem_to_coin(
        self,
        transaction: FSTransaction,
        uid: str,
        gem_amount: int,
    ) -> dict:
        RATE = 50
        user_ref = self._user_ref(uid)
        snapshot = transaction.get(user_ref)

        if not snapshot.exists:
            raise ValueError(f"User {uid} not found")

        data = snapshot.to_dict()
        credits = data.get("credits", {})
        current_gem = credits.get("gem", 0)
        current_coin = credits.get("coin", 0)

        if current_gem < gem_amount:
            raise ValueError("Insufficient gem balance")

        now = _now()
        new_gem = current_gem - gem_amount
        new_coin = current_coin + gem_amount * RATE

        transaction.update(user_ref, {
            "gem_balance": new_gem,
            "coin_balance": new_coin,
            "updated_at": now,
        })

        gem_tx_ref = self._tx_ref()
        transaction.set(gem_tx_ref, {
            "tx_id": gem_tx_ref.id,
            "uid": uid,
            "type": TransactionType.GEM_TO_COIN.value,
            "currency": CurrencyType.GEM.value,
            "amount": -gem_amount,
            "balance_after": new_gem,
            "created_at": now,
        })

        coin_tx_ref = self._tx_ref()
        coin_tx_data = {
            "tx_id": coin_tx_ref.id,
            "uid": uid,
            "type": TransactionType.GEM_TO_COIN.value,
            "currency": CurrencyType.COIN.value,
            "amount": gem_amount * RATE,
            "coin_balance": new_coin,
            "created_at": now,
        }
        transaction.set(coin_tx_ref, coin_tx_data)
        return coin_tx_data

    # ── 공개 API: 출석 (모든 계정) ───────────────────────

    def grant_daily_coin(self, uid: str) -> dict:
        """매일 50코인 (모든 계정, 24시간 1회, 유효기간 24시간)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        # ── 내부 Closure 패턴 적용: 출석 코인 (TOCTOU 방지 — 중복 체크/업데이트 원자 처리) ──
        @firestore.transactional
        def _apply_daily_coin(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            
            if not snapshot.exists:
                raise ValueError(f"User {uid} not found")

            data = snapshot.to_dict()
            last = data.get("daily_status", {}).get("last_daily_coin")
            if last and isinstance(last, datetime):
                if (_now() - last) < timedelta(hours=24):
                    raise ValueError("Daily coin already claimed")

            current = data.get("credits", {}).get("coin", 0)
            amount = REWARD_COINS[TransactionType.DAILY_COIN]
            new_balance = current + amount

            transaction.update(user_ref, {
                "credits.coin": new_balance,
                "daily_status.last_daily_coin": now,
                "updated_at": now,
            })

            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.DAILY_COIN.value,
                "currency": CurrencyType.COIN.value,
                "amount": amount,
                "balance_after": new_balance,
                "expires_at": now + COIN_TTL[TransactionType.DAILY_COIN],
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        result = _apply_daily_coin(transaction)
        logger.info(f"Daily coin granted: {uid}")
        return result

    def grant_ad_coin(self, uid: str) -> dict:
        """광고 시청 20코인 (모든 계정, 하루 3회, 유효기간 24시간)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        # ── 내부 Closure 패턴 적용: 광고 코인 (TOCTOU 방지) ────────────────────
        @firestore.transactional
        def _apply_ad_coin(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)

            if not snapshot.exists:
                raise ValueError(f"User {uid} not found")

            data = snapshot.to_dict()
            daily = data.get("daily_status", {})
            today = _today_str()
            last_date = daily.get("last_ad_watch_date", "")
            count = daily.get("ad_watch_count", 0) if last_date == today else 0

            if count >= MAX_AD_PER_DAY:
                raise ValueError(f"Max ad watch limit ({MAX_AD_PER_DAY}) reached today")

            current = data.get("credits", {}).get("coin", 0)
            amount = REWARD_COINS[TransactionType.AD_WATCH]
            new_balance = current + amount


            transaction.update(user_ref, {
                "coin_balance": new_balance,
                "daily_status.ad_watch_count": count + 1,
                "daily_status.last_ad_watch_date": today,
                "updated_at": now,
            })

            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.AD_WATCH.value,
                "currency": CurrencyType.COIN.value,
                "amount": amount,
                "coin_balance": new_balance,
                "expires_at": now + COIN_TTL[TransactionType.AD_WATCH],
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        result = self._apply_ad_coin(transaction)
        logger.info(f"Ad coin granted: {uid}")
        return result

    # ── 공개 API: 보상 (첫 계정만) ───────────────────────

    def grant_phone_verify_reward(self, uid: str) -> dict:
        """전화번호 인증 50코인 — 기기/전화번호 첫 계정만"""
        user_ref = self._user_ref(uid)
        user_data = user_ref.get().to_dict() or {}

        self._assert_reward_eligible(user_data)

        if user_data.get("reward_flags", {}).get("phone_verified"):
            raise ValueError("Phone verify reward already claimed")

        transaction = self.db.transaction()
        result = self._apply_coin(
            transaction, uid,
            amount=REWARD_COINS[TransactionType.PHONE_VERIFY_REWARD],
            tx_type=TransactionType.PHONE_VERIFY_REWARD,
        )
        user_ref.update({"reward_flags.phone_verified": True})
        return result

    def grant_first_content_reward(self, uid: str) -> dict:
        """첫 콘텐츠 게시 100코인 — 기기/전화번호 첫 계정만"""
        user_ref = self._user_ref(uid)
        user_data = user_ref.get().to_dict() or {}

        self._assert_reward_eligible(user_data)

        if user_data.get("reward_flags", {}).get("first_content_posted"):
            raise ValueError("First content reward already claimed")

        transaction = self.db.transaction()
        result = self._apply_coin(
            transaction, uid,
            amount=REWARD_COINS[TransactionType.FIRST_CONTENT_REWARD],
            tx_type=TransactionType.FIRST_CONTENT_REWARD,
        )
        user_ref.update({"reward_flags.first_content_posted": True})
        return result

    def grant_viral_content_reward(self, uid: str, content_id: str) -> dict:
        """흥행 기대치 90점+ 200코인 — 기기/전화번호 첫 계정만, 콘텐츠별 1회"""
        user_ref = self._user_ref(uid)
        user_data = user_ref.get().to_dict() or {}

        self._assert_reward_eligible(user_data)

        content_ref = self.db.collection("contents_private").document(content_id)
        content_data = content_ref.get().to_dict() or {}

        if content_data.get("viral_reward_granted"):
            raise ValueError("Viral reward already granted for this content")

        transaction = self.db.transaction()
        result = self._apply_coin(
            transaction, uid,
            amount=REWARD_COINS[TransactionType.VIRAL_CONTENT_REWARD],
            tx_type=TransactionType.VIRAL_CONTENT_REWARD,
            content_id=content_id,
        )
        content_ref.update({"viral_reward_granted": True})
        return result

    # ── 공개 API: 교환/지출/환불 (모든 계정) ────────────

    def gem_to_coin(self, uid: str, gem_amount: int) -> dict:
        """보석 → 코인 교환 (1보석 = 50코인, 단일 트랜잭션)"""
        transaction = self.db.transaction()
        return self._apply_gem_to_coin(transaction, uid, gem_amount)

    def spend_coin(self, uid: str, amount: int, tx_type: TransactionType, content_id: Optional[str] = None) -> dict:
        """코인 지출"""
        transaction = self.db.transaction()
        return self._apply_coin(transaction, uid, amount=-amount, tx_type=tx_type, content_id=content_id)

    def refund_coin(self, uid: str, amount: int, tx_type: TransactionType, content_id: Optional[str] = None) -> dict:
        """코인 환불"""
        transaction = self.db.transaction()
        return self._apply_coin(transaction, uid, amount=amount, tx_type=tx_type, content_id=content_id)

    def spend_gem(self, uid: str, amount: int, tx_type: TransactionType, content_id: Optional[str] = None) -> dict:
        """보석 지출"""
        transaction = self.db.transaction()
        return self._apply_gem(transaction, uid, amount=-amount, tx_type=tx_type, content_id=content_id)

    def refund_gem(self, uid: str, amount: int, tx_type: TransactionType, content_id: Optional[str] = None) -> dict:
        """보석 환불 (이미지 생성 실패 등)"""
        transaction = self.db.transaction()
        return self._apply_gem(transaction, uid, amount=amount, tx_type=tx_type, content_id=content_id)

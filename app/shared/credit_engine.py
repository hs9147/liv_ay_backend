"""
크레딧 엔진
- 모든 코인/보석 입출금은 이 서비스를 통해 처리
- Firestore 트랜잭션으로 동시성 문제 방지
- 출석 외 보상은 is_reward_eligible=True 계정에만 지급
"""
from datetime import datetime, timedelta, timezone, date
from typing import Optional

_KST = timezone(timedelta(hours=9))
import uuid
import logging

from google.cloud.firestore import Client, DocumentReference, Transaction as FSTransaction, Increment
from google.cloud import firestore

from app.core.errors import AppError
from app.models.transaction import TransactionType, CurrencyType

logger = logging.getLogger(__name__)

# ── 코인 유효기간 ────────────────────────────────────────
COIN_TTL = {
    TransactionType.DAILY_COIN:           timedelta(hours=24),
    TransactionType.AD_WATCH:             timedelta(hours=24),
    TransactionType.PLAY_MISSION:         timedelta(hours=24),
    TransactionType.PHONE_VERIFY_REWARD:  None,  # 영구
    TransactionType.FIRST_CONTENT_REWARD: None,  # 영구
    TransactionType.VIRAL_CONTENT_REWARD: None,  # 영구
    TransactionType.CREATOR_REVENUE:      None,  # 영구
    TransactionType.GEM_TO_COIN:          None,  # 영구
}

# ── 보상 지급액 ──────────────────────────────────────────
REWARD_COINS = {
    TransactionType.DAILY_COIN:           20,
    TransactionType.AD_WATCH:             10,
    TransactionType.PLAY_MISSION:         10,
    TransactionType.PHONE_VERIFY_REWARD:  50,
    TransactionType.FIRST_CONTENT_REWARD: 100,
    TransactionType.VIRAL_CONTENT_REWARD: 200,
}
PRO_DAILY_COIN = 150  # 프로 구독자 매일 코인

MAX_AD_PER_DAY = 3
PLAY_MISSION_TARGET_TURNS = 5  # 일일 플레이 미션: 하루 5턴 플레이


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today_str() -> str:
    return _now().astimezone(_KST).strftime("%Y-%m-%d")


def _kst_midnight_passed(last: datetime) -> bool:
    """last 이후 KST 자정이 지났으면 True."""
    now_kst = _now().astimezone(_KST)
    last_kst = last.astimezone(_KST)
    today_midnight = now_kst.replace(hour=0, minute=0, second=0, microsecond=0)
    return last_kst < today_midnight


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
            raise AppError("NOT_ELIGIBLE_FIRST_ACCOUNT_REWARD")

    # ── 공개 API: 출석 (모든 계정) ───────────────────────

    def grant_daily_coin(self, uid: str) -> dict:
        """매일 코인 (KST 자정 초기화, 유효기간 24시간 / 프로: 150, 일반: 20)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        # ── 내부 Closure 패턴 적용: 출석 코인 (TOCTOU 방지 — 중복 체크/업데이트 원자 처리) ──
        @firestore.transactional
        def _apply_daily_coin(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            last = data.get("daily_status", {}).get("last_daily_coin")
            if last and isinstance(last, datetime):
                if not _kst_midnight_passed(last):
                    raise AppError("DAILY_COIN_ALREADY_CLAIMED")

            current = data.get("credits", {}).get("coin", 0)
            is_pro = data.get("subscription", {}).get("plan") == "pro"
            amount = PRO_DAILY_COIN if is_pro else REWARD_COINS[TransactionType.DAILY_COIN]
            new_balance = current + amount

            transaction.update(user_ref, {
                "credits.coin": new_balance,
                "daily_status.last_daily_coin": now,
                "daily_status.total_attendance_days": Increment(1),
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

    def record_play_turn(self, uid: str, mode: str = "single") -> None:
        """씬 생성이 성공한 턴을 플레이 미션 진행도에 누적한다 (KST 날짜 기준 리셋).
        같은 읽기로 첫 싱글/멀티 플레이 튜토리얼 완료도 함께 기록한다.
        진행도 카운터는 best-effort — 실패해도 턴 처리에 영향을 주지 않는다."""
        try:
            user_ref = self._user_ref(uid)
            today = _today_str()
            data = user_ref.get().to_dict() or {}
            daily = data.get("daily_status", {})
            if daily.get("play_date") == today:
                updates: dict = {"daily_status.play_turns": Increment(1)}
            else:
                updates = {
                    "daily_status.play_date": today,
                    "daily_status.play_turns": 1,
                }
            step = "first_single_play" if mode == "single" else "first_multi_play"
            if not (data.get("tutorial_status") or {}).get(step):
                updates[f"tutorial_status.{step}"] = True
            user_ref.update(updates)
        except Exception:
            logger.error(f"Play turn record failed: {uid}", exc_info=True)

    def record_tutorial_step(self, uid: str, step_id: str) -> None:
        """튜토리얼 미션 완료 기록 (best-effort, 이미 완료면 no-op)."""
        try:
            user_ref = self._user_ref(uid)
            data = user_ref.get().to_dict() or {}
            if not (data.get("tutorial_status") or {}).get(step_id):
                user_ref.update({f"tutorial_status.{step_id}": True})
        except Exception:
            logger.error(f"Tutorial step record failed: {uid} {step_id}", exc_info=True)

    def grant_tutorial_reward(self, uid: str, mission_id: str, currency: str, amount: int) -> dict:
        """튜토리얼 미션 보상 (계정당 1회, 영구 재화, 첫 계정만).
        완료 기록(tutorial_status.{id})이 있어야 수령할 수 있다."""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        @firestore.transactional
        def _apply_tutorial(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            self._assert_reward_eligible(data)
            status = data.get("tutorial_status") or {}
            if not status.get(mission_id):
                raise AppError("TUTORIAL_MISSION_NOT_COMPLETED")
            if status.get(f"{mission_id}_claimed"):
                raise AppError("TUTORIAL_MISSION_ALREADY_CLAIMED")

            field = "credits.gem" if currency == "gem" else "credits.coin"
            current = data.get("credits", {}).get(
                "gem" if currency == "gem" else "coin", 0,
            )
            new_balance = current + amount

            transaction.update(user_ref, {
                field: new_balance,
                f"tutorial_status.{mission_id}_claimed": True,
                "updated_at": now,
            })
            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.TUTORIAL_MISSION.value,
                "currency": currency,
                "amount": amount,
                "balance_after": new_balance,
                "mission_id": mission_id,
                "expires_at": None,
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        result = _apply_tutorial(transaction)
        logger.info(f"Tutorial mission reward granted: {uid} {mission_id}")
        return result

    def grant_play_mission_coin(self, uid: str) -> dict:
        """일일 플레이 미션 보상 (모든 계정, 1회/일, KST 자정 초기화, 유효기간 24시간)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()
        today = _today_str()

        @firestore.transactional
        def _apply_play_mission(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            daily = data.get("daily_status", {})
            turns = daily.get("play_turns", 0) if daily.get("play_date") == today else 0
            if turns < PLAY_MISSION_TARGET_TURNS:
                raise AppError(
                    "PLAY_MISSION_NOT_COMPLETED",
                    progress=turns, target=PLAY_MISSION_TARGET_TURNS,
                )
            if daily.get("last_play_mission_date") == today:
                raise AppError("PLAY_MISSION_ALREADY_CLAIMED")

            amount = REWARD_COINS[TransactionType.PLAY_MISSION]
            new_balance = data.get("credits", {}).get("coin", 0) + amount

            transaction.update(user_ref, {
                "credits.coin": new_balance,
                "daily_status.last_play_mission_date": today,
                "updated_at": now,
            })
            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.PLAY_MISSION.value,
                "currency": CurrencyType.COIN.value,
                "amount": amount,
                "balance_after": new_balance,
                "expires_at": now + COIN_TTL[TransactionType.PLAY_MISSION],
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        result = _apply_play_mission(transaction)
        logger.info(f"Play mission coin granted: {uid}")
        return result

    def grant_ad_coin(self, uid: str) -> dict:
        """광고 시청 10코인 (모든 계정, 하루 3회, 유효기간 24시간)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        # ── 내부 Closure 패턴 적용: 광고 코인 (TOCTOU 방지) ────────────────────
        @firestore.transactional
        def _apply_ad_coin(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)

            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            daily = data.get("daily_status", {})
            today = _today_str()
            last_date = daily.get("last_ad_watch_date", "")
            count = daily.get("ad_watch_count", 0) if last_date == today else 0

            if count >= MAX_AD_PER_DAY:
                raise AppError("AD_WATCH_LIMIT_REACHED", limit=MAX_AD_PER_DAY)

            current = data.get("credits", {}).get("coin", 0)
            amount = REWARD_COINS[TransactionType.AD_WATCH]
            new_balance = current + amount

            transaction.update(user_ref, {
                "credits.coin": new_balance,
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
                "balance_after": new_balance,
                "expires_at": now + COIN_TTL[TransactionType.AD_WATCH],
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        result = _apply_ad_coin(transaction)
        logger.info(f"Ad coin granted: {uid}")
        return result

    def grant_monthly_gem(self, uid: str) -> dict:
        """프로 구독 월정액 150보석 (30일 1회) — 단일 트랜잭션 (중복 수령 방지)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        @firestore.transactional
        def _apply_monthly_gem(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            sub = data.get("subscription") or {}
            if sub.get("plan", "free") != "pro":
                raise AppError("PRO_SUBSCRIBER_ONLY_GEMS")

            expires_at = sub.get("expires_at")
            if expires_at and isinstance(expires_at, datetime) and now > expires_at:
                raise AppError("SUBSCRIPTION_EXPIRED")

            next_grant = sub.get("next_gem_grant")
            if next_grant and isinstance(next_grant, datetime) and now < next_grant:
                raise AppError("GEM_REFILL_NOT_YET_AVAILABLE")

            amount = 150
            new_balance = data.get("credits", {}).get("gem", 0) + amount

            transaction.update(user_ref, {
                "credits.gem": new_balance,
                "subscription.next_gem_grant": now + timedelta(days=30),
                "updated_at": now,
            })
            transaction.set(tx_ref, {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.PRO_MONTHLY_GEM.value,
                "currency": CurrencyType.GEM.value,
                "amount": amount,
                "balance_after": new_balance,
                "expires_at": None,
                "created_at": now,
            })
            return {"balance_after": new_balance, "amount": amount}

        result = _apply_monthly_gem(transaction)
        logger.info(f"Monthly gem granted: {uid}, amount=150")
        return result

    # ── 공개 API: 보상 (첫 계정만) ───────────────────────

    def grant_phone_verify_reward(self, uid: str) -> dict:
        """전화번호 인증 5보석 — 기기/전화번호 첫 계정만 (단일 트랜잭션)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()

        @firestore.transactional
        def _apply(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            self._assert_reward_eligible(data)
            if data.get("reward_flags", {}).get("phone_verified"):
                raise AppError("PHONE_VERIFY_REWARD_ALREADY_CLAIMED")

            amount = 5
            new_balance = data.get("credits", {}).get("gem", 0) + amount
            transaction.update(user_ref, {
                "credits.gem": new_balance,
                "reward_flags.phone_verified": True,
                "updated_at": now,
            })
            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.PHONE_VERIFY_REWARD.value,
                "currency": CurrencyType.GEM.value,
                "amount": amount,
                "balance_after": new_balance,
                "expires_at": None,
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        return _apply(transaction)

    def grant_first_content_reward(self, uid: str) -> dict:
        """첫 콘텐츠 게시 100코인 — 기기/전화번호 첫 계정만 (단일 트랜잭션)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        tx_ref = self._tx_ref()
        now = _now()
        amount = REWARD_COINS[TransactionType.FIRST_CONTENT_REWARD]

        @firestore.transactional
        def _apply(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            self._assert_reward_eligible(data)
            if data.get("reward_flags", {}).get("first_content_posted"):
                raise AppError("FIRST_CONTENT_REWARD_ALREADY_CLAIMED")

            new_balance = data.get("credits", {}).get("coin", 0) + amount
            transaction.update(user_ref, {
                "credits.coin": new_balance,
                "reward_flags.first_content_posted": True,
                "updated_at": now,
            })
            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.FIRST_CONTENT_REWARD.value,
                "currency": CurrencyType.COIN.value,
                "amount": amount,
                "balance_after": new_balance,
                "expires_at": None,
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        return _apply(transaction)

    def grant_viral_content_reward(self, uid: str, content_id: str) -> dict:
        """흥행 기대치 90점+ 200코인 — 기기/전화번호 첫 계정만, 콘텐츠별 1회 (단일 트랜잭션)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        content_ref = self.db.collection("contents_private").document(content_id)
        tx_ref = self._tx_ref()
        now = _now()
        amount = REWARD_COINS[TransactionType.VIRAL_CONTENT_REWARD]

        @firestore.transactional
        def _apply(transaction: FSTransaction) -> dict:
            # 트랜잭션 규칙: 모든 읽기를 쓰기보다 먼저 수행
            user_snap = user_ref.get(transaction=transaction)
            content_snap = content_ref.get(transaction=transaction)
            if not user_snap.exists:
                raise AppError("USER_NOT_FOUND")

            user_data = user_snap.to_dict()
            self._assert_reward_eligible(user_data)

            content_data = content_snap.to_dict() or {}
            if content_data.get("viral_reward_granted"):
                raise AppError("VIRAL_REWARD_ALREADY_GRANTED")

            new_balance = user_data.get("credits", {}).get("coin", 0) + amount
            transaction.update(content_ref, {"viral_reward_granted": True})
            transaction.update(user_ref, {
                "credits.coin": new_balance,
                "reward_flags.has_achieved_90_score": True,
                "updated_at": now,
            })
            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": TransactionType.VIRAL_CONTENT_REWARD.value,
                "currency": CurrencyType.COIN.value,
                "amount": amount,
                "balance_after": new_balance,
                "content_id": content_id,
                "expires_at": None,
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        return _apply(transaction)

    # ── 공개 API: 교환/지출/환불 (모든 계정) ────────────

    def gem_to_coin(self, uid: str, gem_amount: int) -> dict:
        """보석 → 코인 교환 (1보석 = 50코인, 단일 트랜잭션)"""
        RATE = 50
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        now = _now()
        gem_tx_ref = self._tx_ref()
        coin_tx_ref = self._tx_ref()

        # ── 내부: 보석→코인 교환 (단일 트랜잭션) ─────────────
        @firestore.transactional
        def _apply_gem_to_coin(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)

            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            credits = data.get("credits", {})
            current_gem = credits.get("gem", 0)
            current_coin = credits.get("coin", 0)

            if current_gem < gem_amount:
                raise AppError("INSUFFICIENT_GEM_BALANCE")

            new_gem = current_gem - gem_amount
            new_coin = current_coin + gem_amount * RATE

            transaction.update(user_ref, {
                "credits.gem": new_gem,
                "credits.coin": new_coin,
                "updated_at": now,
            })

            transaction.set(gem_tx_ref, {
                "tx_id": gem_tx_ref.id,
                "uid": uid,
                "type": TransactionType.GEM_TO_COIN.value,
                "currency": CurrencyType.GEM.value,
                "amount": -gem_amount,
                "balance_after": new_gem,
                "created_at": now,
            })

            coin_tx_data = {
                "tx_id": coin_tx_ref.id,
                "uid": uid,
                "type": TransactionType.GEM_TO_COIN.value,
                "currency": CurrencyType.COIN.value,
                "amount": gem_amount * RATE,
                "balance_after": new_coin,
                "created_at": now,
            }
            transaction.set(coin_tx_ref, coin_tx_data)
            return {"coin_balance": new_coin, "gem_balance": new_gem}

        return _apply_gem_to_coin(transaction)

    def apply_coin(self, uid: str, amount: int, tx_type: TransactionType, content_id: Optional[str] = None, consumer_uid: Optional[str] = None) -> dict:
        """코인 지출 또는 환불"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        now = _now()
        ttl = COIN_TTL.get(tx_type)
        tx_ref = self._tx_ref()

        # ── 내부: 코인 증감 ──────────────────────────────────
        @firestore.transactional
        def _apply_coin(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)

            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            current = data.get("credits", {}).get("coin", 0)
            new_balance = current + amount

            if new_balance < 0:
                raise AppError("INSUFFICIENT_COIN_BALANCE")

            expires_at = (now + ttl) if ttl else None

            transaction.update(user_ref, {
                "credits.coin": new_balance,
                "updated_at": now,
            })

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

        return _apply_coin(transaction)

    def apply_gem(self, uid: str, amount: int, rate: int, tx_type: TransactionType, content_id: Optional[str] = None, consumer_uid: Optional[str] = None) -> dict:
        """보석 지출 또는 환불"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        now = _now()
        tx_ref = self._tx_ref()

        # ── 내부: 보석 증감 ──────────────────────────────────
        @firestore.transactional
        def _apply_gem(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)

            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            current = data.get("credits", {}).get("gem", 0)
            new_balance = current + amount

            gem_rate = data.get("credits", {}).get("gem_rate", 0)
            if new_balance > 0 and rate > 0 and tx_type == TransactionType.PURCHASE_GEM:
                gem_rate = (current * gem_rate + amount * rate) / new_balance

            if new_balance < 0:
                raise AppError("INSUFFICIENT_GEM_BALANCE")

            transaction.update(user_ref, {
                "credits.gem": new_balance,
                "credits.gem_rate": gem_rate,
                "updated_at": now,
            })

            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": tx_type.value,
                "currency": CurrencyType.GEM.value,
                "amount": amount,
                "rate_after": gem_rate,
                "balance_after": new_balance,
                "content_id": content_id,
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        return _apply_gem(transaction)

    def apply_cash(self, uid: str, amount: int, tx_type: TransactionType, content_id: Optional[str] = None, consumer_uid: Optional[str] = None) -> dict:
        """캐시 적립 또는 차감 (1캐시=1원)"""
        transaction = self.db.transaction()
        user_ref = self._user_ref(uid)
        now = _now()
        tx_ref = self._tx_ref()

        @firestore.transactional
        def _apply_cash(transaction: FSTransaction) -> dict:
            snapshot = user_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise AppError("USER_NOT_FOUND")

            data = snapshot.to_dict()
            current = data.get("credits", {}).get("cash", 0)
            new_balance = current + amount
            if new_balance < 0:
                raise AppError("INSUFFICIENT_CASH_BALANCE")

            transaction.update(user_ref, {
                "credits.cash": new_balance,
                "updated_at": now,
            })

            tx_data = {
                "tx_id": tx_ref.id,
                "uid": uid,
                "type": tx_type.value,
                "currency": CurrencyType.CASH.value,
                "amount": amount,
                "balance_after": new_balance,
                "content_id": content_id,
                "consumer_uid": consumer_uid,
                "created_at": now,
            }
            transaction.set(tx_ref, tx_data)
            return tx_data

        return _apply_cash(transaction)

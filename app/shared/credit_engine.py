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
from app.models.settlement import PRO_DAILY_GEM, PRO_PERIOD_DAYS, PRO_PRICE_KRW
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

# ── 젬 유효기간 ──────────────────────────────────────────
# 유상·무상 구분 없이 지급일로부터 1년. 전자상거래 심사 기준상 유상 충전재화의
# 이용 가능 기간은 결제일로부터 1년 이내여야 한다.
GEM_TTL = timedelta(days=365)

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


def gem_lots_after(lots, balance: int, delta: int, now: datetime, order_id: Optional[str] = None):
    """만료된 젬을 걷어내고 delta를 반영한 (로트 목록, 잔액)을 만든다.

    젬은 잔액 하나로만 들고 있으면 '언제 지급된 젬인지'를 알 수 없어 유효기간을
    적용할 수 없다. 그래서 지급 단위(로트)로 나눠 두고, 차감은 만료가 이른
    로트부터 가져간다.

    로트 정보가 없는 기존 계정은 현재 잔액을 한 덩어리로 보고 지금부터 유효기간을
    센다(이미 지급된 젬을 소급해서 소멸시키지 않는다).
    """
    if lots is None:
        lots = [{"amount": balance, "expires_at": now + GEM_TTL}] if balance > 0 else []

    live = [dict(lot) for lot in lots if lot.get("expires_at") and lot["expires_at"] > now]
    live.sort(key=lambda lot: lot["expires_at"])

    if delta > 0:
        lot = {"amount": delta, "expires_at": now + GEM_TTL}
        # 어느 주문으로 받은 보석인지 남겨 둔다. 환불 때 그 주문의 남은 수량을
        # 정확히 세기 위해서다(잔액만 보면 다른 경로로 받은 보석과 섞인다).
        if order_id:
            lot["order_id"] = order_id
        live.append(lot)
    elif delta < 0:
        remaining = -delta
        for lot in live:
            if remaining <= 0:
                break
            taken = min(lot["amount"], remaining)
            lot["amount"] -= taken
            remaining -= taken
        if remaining > 0:
            raise AppError("INSUFFICIENT_GEM_BALANCE")
        live = [lot for lot in live if lot["amount"] > 0]

    return live, sum(lot["amount"] for lot in live)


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

    def apply_gem(self, uid: str, amount: int, rate: int, tx_type: TransactionType, content_id: Optional[str] = None, consumer_uid: Optional[str] = None, order_id: Optional[str] = None) -> dict:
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
            credits = data.get("credits", {})
            # 만료분을 먼저 걷어낸 잔액을 기준으로 증감한다.
            live_lots, live_balance = gem_lots_after(
                credits.get("gem_lots"), credits.get("gem", 0), 0, now,
            )
            lots, new_balance = gem_lots_after(live_lots, live_balance, amount, now, order_id)

            gem_rate = credits.get("gem_rate", 0)
            if new_balance > 0 and rate > 0 and tx_type == TransactionType.PURCHASE_GEM:
                gem_rate = (live_balance * gem_rate + amount * rate) / new_balance

            transaction.update(user_ref, {
                "credits.gem": new_balance,
                "credits.gem_lots": lots,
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

    def sweep_expired_gems(self, uid: str) -> int:
        """만료된 젬을 정리하고 유효 잔액을 돌려준다.

        지급도 차감도 없는 계정은 apply_gem을 지나가지 않아 잔액에 만료분이 남는다.
        잔액을 보여주는 쪽에서 호출해 만료된 젬이 화면에 남지 않게 한다.
        """
        user_ref = self._user_ref(uid)
        snapshot = user_ref.get()
        if not snapshot.exists:
            return 0

        credits = (snapshot.to_dict() or {}).get("credits", {})
        stored = credits.get("gem", 0)
        now = _now()
        lots, balance = gem_lots_after(credits.get("gem_lots"), stored, 0, now)

        if balance != stored or credits.get("gem_lots") is None:
            user_ref.update({
                "credits.gem": balance,
                "credits.gem_lots": lots,
                "updated_at": now,
            })
        return balance

    def order_gem_remaining(self, uid: str, order_id: str) -> tuple[int, bool]:
        """해당 주문으로 받은 보석 중 아직 남아 있는 수량.

        (남은 수량, 주문 귀속 정보가 있는지)를 돌려준다. 보석은 잔액 하나로도
        관리되지만 그것만 보면 무상 지급분·다른 주문분과 섞여, 산 만큼 다 쓰고도
        남의 보석으로 잔액을 채워 환불받을 수 있다. 주문별 로트로 세어 막는다.
        """
        snapshot = self._user_ref(uid).get()
        if not snapshot.exists:
            return 0, False

        credits = (snapshot.to_dict() or {}).get("credits", {})
        lots, _ = gem_lots_after(credits.get("gem_lots"), credits.get("gem", 0), 0, _now())
        tagged = any(lot.get("order_id") for lot in lots)
        return sum(lot["amount"] for lot in lots if lot.get("order_id") == order_id), tagged

    def grant_pro_daily_gem(self, uid: str) -> int:
        """Pro 구독자에게 경과일만큼 젬을 채워 준다(하루 PRO_DAILY_GEM개).

        접속하지 않은 날이 있어도 다음 호출 때 밀린 일수를 함께 지급하며,
        한 구독 주기에 PRO_PERIOD_DAYS일치를 넘겨 주지 않는다.
        지급한 젬 수를 돌려준다(지급할 것이 없으면 0).
        """
        user_ref = self._user_ref(uid)
        snapshot = user_ref.get()
        if not snapshot.exists:
            return 0

        sub = (snapshot.to_dict() or {}).get("subscription", {})
        started_at = sub.get("started_at")
        if sub.get("plan") != "pro" or not isinstance(started_at, datetime):
            return 0

        # 결제 당일이 1일차다.
        elapsed_days = (_now() - started_at).days
        granted_days = int(sub.get("gem_granted_days", 0))
        due_days = min(PRO_PERIOD_DAYS, elapsed_days + 1) - granted_days
        if due_days <= 0:
            return 0

        amount = due_days * PRO_DAILY_GEM
        self.apply_gem(
            uid=uid,
            amount=amount,
            rate=PRO_PRICE_KRW / (PRO_PERIOD_DAYS * PRO_DAILY_GEM),
            tx_type=TransactionType.PRO_MONTHLY_GEM,
        )
        user_ref.update({"subscription.gem_granted_days": granted_days + due_days})
        logger.info(f"Pro daily gem granted: {uid} +{amount} ({due_days}d)")
        return amount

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

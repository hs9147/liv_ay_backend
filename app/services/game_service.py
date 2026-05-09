"""
게임 서비스
- 세션 시작/이어하기 (슬롯 3개)
- 다음 장면 생성 (AI 호출 → Firestore Write → Flutter Stream 수신)
- 1:1 캐릭터 채팅
- 선차감 후처리 (실패 시 롤백)
"""
from datetime import datetime, timezone
from typing import Optional
import uuid
import logging

from google.cloud.firestore import Client, Increment

from app.models.game import (
    GameStartRequest, GameNextRequest, GameChatRequest,
    GameScene, Layer2State, SceneStatus,
)
from app.models.transaction import TransactionType
from app.services.context_builder import ContextBuilder
from app.services.vertex_ai_service import VertexAIService
from app.services.credit_engine import CreditEngine
from app.services.temp_char_service import TempCharService
from app.services.monitor_service import MonitorService
from app.models.monitor import RequestType

logger = logging.getLogger(__name__)

MAX_SLOTS = 3
CUSTOM_TEXT_COIN_COST = 10


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _session_doc_id(uid: str, content_id: str) -> str:
    return f"{uid}_{content_id}"


class GameService:
    def __init__(self, db: Client):
        self.db = db
        self.context_builder = ContextBuilder()
        self.ai_service = VertexAIService()
        self.credit = CreditEngine(db)
        self.monitor = MonitorService(db)
        self.temp_char = TempCharService(db)

    def _session_ref(self, uid: str, content_id: str):
        return self.db.collection("gameSessions").document(
            _session_doc_id(uid, content_id)
        )

    def _content_priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _content_pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    # ── 세션 목록 ─────────────────────────────────────────
    def get_sessions(self, uid: str) -> list[dict]:
        """내 저장된 세션 목록 (최대 3개)"""
        docs = (
            self.db.collection("gameSessions")
            .where("uid", "==", uid)
            .order_by("updated_at", direction="DESCENDING")
            .get()
        )
        session_list = [d.to_dict() for d in docs]
        if not session_list:
            return []

        # N+1 방지: 콘텐츠 제목 일괄 조회
        content_ids = [d["content_id"] for d in session_list]
        pub_refs = [self._content_pub_ref(cid) for cid in content_ids]
        pub_docs = {d.id: d.to_dict() for d in self.db.get_all(pub_refs) if d.exists}

        return [
            {
                "slot": d.get("slot"),
                "session_id": d.get("session_id"),
                "content_id": d["content_id"],
                "content_title": pub_docs.get(d["content_id"], {}).get("title", ""),
                "turn_count": d.get("layer2_state", {}).get("turn_count", 0),
                "updated_at": d.get("updated_at"),
            }
            for d in session_list
        ]

    def delete_session(self, uid: str, content_id: str) -> None:
        """세션 삭제 (슬롯 확보용)"""
        ref = self._session_ref(uid, content_id)
        if not ref.get().exists:
            raise ValueError("Session not found")
        ref.delete()
        logger.info(f"Session deleted: {uid}_{content_id}")

    # ── 게임 시작 ─────────────────────────────────────────
    async def start_game(self, uid: str, req: GameStartRequest) -> dict:
        """
        게임 세션 시작 또는 이어하기
        - 기존 세션 있으면 이어하기
        - force_new=True면 덮어쓰기
        - 슬롯 꽉 차면 409 반환 (클라이언트가 삭제 후 재요청)
        """
        content_id = req.content_id

        # 콘텐츠 유효성 확인
        pub_data, priv_data = self._load_content(content_id)

        # 기존 세션 확인
        session_ref = self._session_ref(uid, content_id)
        existing = session_ref.get()

        if existing.exists and not req.force_new:
            # 이어하기
            session_data = existing.to_dict()
            logger.info(f"Resuming session: {uid}_{content_id}")
            return {
                "session_id": session_data["session_id"],
                "slot": session_data["slot"],
                "is_new": False,
                "first_scene": session_data.get("current_scene"),
            }

        # 새 세션 시작 전 슬롯 체크
        if not existing.exists:
            current_sessions = self.get_sessions(uid)
            if len(current_sessions) >= MAX_SLOTS:
                raise ValueError(
                    f"Session slots full ({MAX_SLOTS}). "
                    "Please delete an existing session first."
                )

        # 새 세션 생성
        session_id = str(uuid.uuid4())
        now = _now()

        session_doc = {
            "session_id": session_id,
            "uid": uid,
            "content_id": content_id,
            "slot": req.slot,
            "current_scene": {"status": SceneStatus.PROCESSING.value},
            "layer2_state": {
                "location": "",
                "unlocked_characters": [],
                "choices_history": [],
                "turn_count": 0,
                "session_started_at": now,
                "temp_char_cache": {},
            },
            "updated_at": now,
        }
        session_ref.set(session_doc)

        # 첫 장면 생성
        first_scene = await self._generate_scene(
            uid=uid,
            session_id=session_id,
            content_id=content_id,
            pub_data=pub_data,
            priv_data=priv_data,
            layer2_state=session_doc["layer2_state"],
            temp_cache=session_doc["layer2_state"]["temp_char_cache"],
            user_input=None,
            choice_text=None,
        )

        # play_count, unique_user_count 증가 (+ 일일 카운터)
        self._increment_play_stats(uid, content_id, is_new_session=True)

        logger.info(f"New session started: {uid}_{content_id}")
        return {
            "session_id": session_id,
            "slot": req.slot,
            "is_new": True,
            "first_scene": first_scene,
        }

    # ── 다음 장면 ─────────────────────────────────────────
    async def next_scene(self, uid: str, req: GameNextRequest) -> dict:
        """
        유저 입력 처리 → AI 장면 생성 → Firestore Write
        Flutter는 gameSessions Stream으로 자동 수신

        흐름:
        1. 코인 선차감 (직접 입력 시 10코인)
        2. Firestore status → "processing" Write
        3. Vertex AI 호출
        4. Firestore current_scene Write (status: "ready")
        5. 실패 시 코인 롤백
        """
        session_ref = self._session_ref(uid, req.content_id)
        session_data = session_ref.get().to_dict()
        if not session_data:
            raise ValueError("Session not found")

        if session_data["session_id"] != req.session_id:
            raise ValueError("Session ID mismatch")

        pub_data, priv_data = self._load_content(req.content_id)
        layer2 = session_data.get("layer2_state", {})

        # 선택지 텍스트 확인
        choice_text = None
        is_custom = False
        if req.choice_id is not None:
            current = session_data.get("current_scene", {})
            choices = current.get("choices", [])
            for c in choices:
                if c.get("id") == req.choice_id:
                    is_custom = c.get("is_custom", False)
                    choice_text = c.get("text")
                    break

        # 직접 입력 처리
        user_input = req.custom_text if is_custom else None
        coin_spent = 0
        coin_tx = None

        if user_input:
            try:
                coin_tx = self.credit.apply_coin(
                    uid=uid,
                    amount=-CUSTOM_TEXT_COIN_COST,
                    tx_type=TransactionType.CUSTOM_TEXT,
                    content_id=req.content_id,
                )
                coin_spent = CUSTOM_TEXT_COIN_COST
            except ValueError:
                raise ValueError("Insufficient coin balance")

        # Firestore: processing 상태로 업데이트 (Flutter 로딩 스피너)
        session_ref.update({
            "current_scene": {"status": SceneStatus.PROCESSING.value},
            "updated_at": _now(),
        })

        # 모니터링: 예산 캡 + 유저 일일 한도 검사
        req_type = RequestType.GAME_NEXT
        try:
            self.monitor.check_and_increment(uid, req_type)
        except ValueError as e:
            raise ValueError(str(e))

        try:
            # AI 장면 생성
            temp_cache = layer2.get("temp_char_cache", {})
            scene = await self._generate_scene(
                uid=uid,
                session_id=req.session_id,
                content_id=req.content_id,
                pub_data=pub_data,
                priv_data=priv_data,
                layer2_state=layer2,
                temp_cache=temp_cache,
                user_input=user_input,
                choice_text=choice_text if not is_custom else None,
            )

            # Layer2 상태 업데이트
            turn = layer2.get("turn_count", 0) + 1
            history = layer2.get("choices_history", [])
            history.append({
                "turn": turn,
                "situation": scene.get("situation", ""),
                "user_action": user_input or choice_text or "",
                "ai_understood": scene.get("ai_understood", ""),
            })

            session_ref.update({
                "layer2_state.turn_count": turn,
                "layer2_state.choices_history": history[-20:],
                "updated_at": _now(),
            })

            # 트렌딩 자동 연장용 일일 활동 카운터
            self._increment_play_stats(uid, req.content_id, is_new_session=False)

            self.monitor.log_request(uid, req_type, success=True, content_id=req.content_id)

            should_show_rating = self._should_show_rating(uid, req.content_id, turn)
            coin_balance = self._get_coin_balance(uid)

            return {
                **scene,
                "coin_spent": coin_spent,
                "coin_balance": coin_balance,
                "should_show_rating": should_show_rating,
                "turn_count": turn,
            }

        except Exception as e:
            self.monitor.log_request(uid, req_type, success=False, content_id=req.content_id)
            # 실패 시 코인 환불
            if coin_tx:
                try:
                    self.credit.apply_coin(
                        uid=uid,
                        amount=CUSTOM_TEXT_COIN_COST,
                        tx_type=TransactionType.CUSTOM_TEXT_REFUND,
                        content_id=req.content_id,
                    )
                except Exception as re:
                    logger.error(f"Coin rollback failed: {re}")

            session_ref.update({
                "current_scene": {"status": SceneStatus.ERROR.value},
                "updated_at": _now(),
            })
            raise

    # ── 1:1 캐릭터 채팅 ──────────────────────────────────
    async def chat_with_character(
        self, uid: str, content_id: str, character_id: str, req: GameChatRequest
    ) -> dict:
        """해금된 캐릭터와 1:1 대화"""
        session_ref = self._session_ref(uid, content_id)
        session_data = session_ref.get().to_dict() or {}
        unlocked = session_data.get("layer2_state", {}).get("unlocked_characters", [])

        if character_id not in unlocked:
            raise PermissionError("Character not unlocked yet")

        _, priv_data = self._load_content(content_id)

        character = next(
            (c for c in priv_data.get("characters", []) if c["character_id"] == character_id),
            None,
        )
        if not character:
            raise ValueError("Character not found")

        system_prompt, user_msg = self.context_builder.build_chat_prompt(
            character=character,
            context=priv_data.get("context", ""),
            message=req.message,
            layer2_state=session_data.get("layer2_state", {}),
        )

        result = await self.ai_service.generate_chat_reply(system_prompt, user_msg)

        return {
            "character_id": character_id,
            "reply": result.get("reply", ""),
            "character_mood": result.get("mood", "neutral"),
        }

    # ── 내부 헬퍼 ────────────────────────────────────────

    def _load_content(self, content_id: str) -> tuple[dict, dict]:
        """pub + priv 동시 로드"""
        pub = self._content_pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")
        pub_data = pub.to_dict()
        if pub_data.get("is_hidden"):
            raise ValueError("Content is hidden")

        priv = self._content_priv_ref(content_id).get()
        if not priv.exists:
            raise ValueError("Content data not found")

        return pub_data, priv.to_dict()

    async def _generate_scene(
        self,
        uid: str,
        session_id: str,
        content_id: str,
        pub_data: dict,
        priv_data: dict,
        layer2_state: dict,
        temp_cache: dict,
        user_input: Optional[str],
        choice_text: Optional[str],
    ) -> dict:
        """AI 장면 생성 → Firestore Write"""
        system_prompt, user_msg = self.context_builder.build_game_prompt(
            context=priv_data.get("context", ""),
            characters=priv_data.get("characters", []),
            background=priv_data.get("background", {}),
            is_adult=pub_data.get("is_adult", False),
            layer2_state=layer2_state,
            user_input=user_input,
            choice_text=choice_text,
        )

        scene_data = await self.ai_service.generate_scene(system_prompt, user_msg)

        scene_id = str(uuid.uuid4())[:8]
        scene_data["scene_id"] = scene_id
        scene_data["status"] = SceneStatus.READY.value

        # 단역 캐릭터 이미지 매칭 (호출부에서 받은 temp_cache 재사용)
        content_char_ids = [
            c.get("character_id", "")
            for c in priv_data.get("characters", [])
        ]
        scene_data = self.temp_char.resolve_scene_characters(
            scene_data=scene_data,
            content_character_ids=content_char_ids,
            session_temp_cache=temp_cache,
        )

        # temp_cache 변경 시 세션에 저장
        saved_cache = layer2_state.get("temp_char_cache", {})
        if temp_cache != saved_cache:
            self._session_ref(uid, content_id).update({
                "layer2_state.temp_char_cache": temp_cache,
            })

        # Firestore Write — Flutter Stream이 자동 감지
        self._session_ref(uid, content_id).update({
            "current_scene": scene_data,
            "updated_at": _now(),
        })

        return scene_data

    def _should_show_rating(self, uid: str, content_id: str, turn: int) -> bool:
        """
        평가 팝업 표시 여부 판단 (서버에서 완전 통제)
        조건:
        - 유저-콘텐츠당 1회만 평가 가능
        - 1차: 5턴 이상 + 세션 시작 1분 이상 경과
        - 2차: 15턴 이상 (미평가 시)
        - 3차: 25턴 이상 (미평가 시) → 이후 중단
        """
        try:
            review_ref = (
                self.db.collection("ratings")
                .document(content_id)
                .collection("reviews")
                .document(uid)
            )
            if review_ref.get().exists:
                return False

            session_data = self._session_ref(uid, content_id).get().to_dict() or {}
            layer2 = session_data.get("layer2_state", {})
            popup_count = layer2.get("rating_popup_count", 0)

            if popup_count >= 3:
                return False

            thresholds = [5, 15, 25]
            threshold = thresholds[popup_count] if popup_count < len(thresholds) else 999

            if turn >= threshold:
                if popup_count == 0:
                    started_at = layer2.get("session_started_at")
                    if started_at and isinstance(started_at, datetime):
                        elapsed = (_now() - started_at).total_seconds()
                        if elapsed < 60:
                            return False

                self._session_ref(uid, content_id).update({
                    "layer2_state.rating_popup_count": popup_count + 1
                })
                return True
        except Exception as e:
            logger.warning(f"Rating popup check failed: {e}")
        return False

    def _get_coin_balance(self, uid: str) -> int:
        """현재 코인 잔액 조회 (응답에 포함하여 프론트 동기화)"""
        try:
            data = self.db.collection("users").document(uid).get().to_dict() or {}
            return data.get("credits", {}).get("coin", 0)
        except Exception:
            return 0

    def _increment_play_stats(
        self,
        uid: str,
        content_id: str,
        is_new_session: bool = False,
    ) -> None:
        """
        play_count, unique_user_count 누적 증가 (best-effort) + 일일 카운터
        - plays_today: 매 액션 당 +1 (트렌딩 점수 계산용)
        - new_users_today: 첫 플레이 유저 +1
        - 매일 자정 admin 트리거가 today → 24h 로 롤오버
        """
        try:
            pub_ref = self._content_pub_ref(content_id)

            # 첫 플레이 유저 여부 확인 (plays/{content_id}/users/{uid})
            play_ref = (
                self.db.collection("plays")
                .document(content_id)
                .collection("users")
                .document(uid)
            )
            is_first_play = not play_ref.get().exists
            if is_first_play:
                play_ref.set({"uid": uid, "first_played_at": _now()})

            # Firestore Increment 사용 — 동시성 안전
            updates = {
                "plays_today": Increment(1),
                "updated_at": _now(),
            }

            if is_new_session:
                updates["play_count"] = Increment(1)
            if is_first_play:
                updates["unique_user_count"] = Increment(1)
                updates["new_users_today"] = Increment(1)

            pub_ref.update(updates)
        except Exception as e:
            logger.warning(f"Play stats update failed: {e}")

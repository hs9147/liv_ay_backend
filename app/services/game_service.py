"""
게임 서비스
- 세션 시작/이어하기 (슬롯 3개)
- 다음 장면 생성 (AI 호출 → Firestore Write → Flutter Stream 수신)
- 1:1 캐릭터 체팅
- Story Manager AI 통합 (상태 관리, 연속 보정, 힌트, 종료)
- RAG: 게임 턴마다 현재 상황 키로 관련 콘텍스트 청크 검색
- Scene Cache: Firestore 기반 재시도 캐시 (세션스코프, Redis-ready)
- Memory Summary: 규칙 기반 요약 (전체 로그 전달 금지)
"""
from datetime import datetime, timezone, timedelta
from typing import Optional
import uuid
import hashlib
import logging

from google.cloud.firestore import Client, Increment

from app.models.game import (
    GameStartRequest, GameNextRequest,
    JoinSessionRequest, MultiReadyRequest,
    HintRequest, EndGameRequest,
    GameScene, Layer2State, SceneStatus,
    GameSession, PlayerAction, SessionType,
)
from app.models.transaction import TransactionType
from app.services.context_builder import ContextBuilder
from app.services.vertex_ai_service import VertexAIService
from app.services.story_manager import StoryManager
from app.services.credit_engine import CreditEngine
from app.services.temp_char_service import TempCharService
from app.services.monitor_service import MonitorService
from app.services.rag_service import RagService
from app.services.session_manager import SessionManager
from app.services.scene_event_extract_service import _parse_json
from app.models.monitor import RequestType

logger = logging.getLogger(__name__)

MAX_SLOTS = 3


def _get_save_slot_limit(user_data: dict) -> int:
    plan = user_data.get("subscription_plan", "free")
    grade = user_data.get("creator_grade", {})
    grade_name = grade.get("grade", "player") if isinstance(grade, dict) else str(grade)
    if plan == "pro" or grade_name == "pro_creator":
        return 10
    return MAX_SLOTS

TEXT_COIN_COST = 2
CUSTOM_TEXT_COIN_COST = 10
HINT_COIN_COST = 1
SCENE_CACHE_TTL_SECONDS = 3600
SCENE_CACHE_COLLECTION = "scene_cache"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class GameService:
    def __init__(self, db: Client):
        self.db = db
        self.context_builder = ContextBuilder()
        self.ai_service = VertexAIService()
        self.story_manager = StoryManager()
        self.credit = CreditEngine(db)
        self.monitor = MonitorService(db)
        self.temp_char = TempCharService(db)
        self.rag_service = RagService(db)
        self.session_manager = SessionManager(db)

    def _session_ref(self, session_id: str):
        return self.db.collection("gameSessions").document(session_id)

    def _content_priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _content_pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    # ── 세션 목록 ────────────────────────────────────────────
    def get_sessions(self, uid: str) -> list[dict]:
        docs = (
            self.db.collection("gameSessions")
            .where("players", "array_contains", uid)
            .order_by("updated_at", direction="DESCENDING")
            .get()
        )
        seen: set[str] = set()
        session_list: list[dict] = []
        for d in docs:
            doc = d.to_dict()
            sid = doc.get("session_id", "")
            if sid and sid not in seen:
                seen.add(sid)
                session_list.append(doc)

        if not session_list:
            return []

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
                "is_my_content": d.get("is_my_content", False),
                "updated_at": d.get("updated_at"),
            }
            for d in session_list
        ]

    def delete_session(self, uid: str, session_id: str) -> None:
        ref = self._session_ref(session_id)
        doc = ref.get()
        if not doc.exists:
            raise ValueError("Session not found")
        data = doc.to_dict() or {}
        if uid not in data.get("players", []) and data.get("host_uid") != uid:
            raise PermissionError("Not your session")
        ref.delete()

    # ── 게임 시작 ────────────────────────────────────────────
    async def start_game(self, uid: str, req: GameStartRequest) -> dict:
        content_id = req.content_id
        pub_data, priv_data = self._load_content(content_id)

        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        slot_limit = _get_save_slot_limit(user_data)
        game_language = user_data.get("game_language", "ko")
        current_sessions = self.get_sessions(uid)
        if len(current_sessions) >= slot_limit:
            raise ValueError(f"Session slots full ({slot_limit}).")

        session_id = str(uuid.uuid4())
        now = _now()

        characters = priv_data.get("characters", [])
        events = priv_data.get("events", [])
        char_states = self.story_manager.init_char_states(
            characters, priv_data.get("character_relationships", [])
        )
        intro_world = events[0].get("world_state") if events else None
        world_state = self.story_manager.init_world_state(events, initial_world=intro_world)

        player_nickname = user_data.get("nickname", "")
        if player_nickname:
            protagonist = next((c for c in characters if c.get("is_protagonist")), None)
            if protagonist:
                real_name = (protagonist.get("static") or {}).get("name", "")
                if real_name and real_name != player_nickname and real_name in char_states:
                    char_states[player_nickname] = char_states.pop(real_name)
                    for state in char_states.values():
                        rels = state.get("relationships", {})
                        if real_name in rels:
                            rels[player_nickname] = rels.pop(real_name)
        session_doc = {
            "session_id": session_id,
            "uid": uid,
            "host_uid": uid,
            "players": [uid],
            "session_type": SessionType.SINGLE.value,
            "lobby_status": "playing",
            "action_queue": [],
            "content_id": content_id,
            "slot": req.slot,
            "game_language": game_language,
            "player_nickname": player_nickname,
            "is_my_content": req.is_my_content,
            "scene_status": SceneStatus.PROCESSING.value,
            "current_scene": {},
            "layer2_state": {
                "choices_history": [],
                "turn_count": 0,
                "session_started_at": now,
                "temp_char_cache": {},
                "char_states": char_states,
                "world_state": world_state,
                "party_states": {
                    uid: {
                        "consecutive": {
                            "last_type": None, "count": 0,
                            "risk_modifier": 1.0, "change_modifier": 1.0,
                        },
                    },
                },
            },
            "updated_at": now,
        }
        self._session_ref(session_id).set(session_doc)

        first_scene = await self._generate_scene(
            session_id=session_id,
            content_id=content_id,
            pub_data=pub_data,
            priv_data=priv_data,
            layer2_state=session_doc["layer2_state"],
            temp_cache=session_doc["layer2_state"]["temp_char_cache"],
            is_custom=True,
            choice_text=None,
            game_language=game_language,
            player_nickname=player_nickname,
        )

        # 최초 세션: 도입 사건 기준 전체 캐릭터 목표 초기 생성
        layer2_init = session_doc["layer2_state"]
        intro_events = priv_data.get("events", [])
        if intro_events:
            await self._update_char_goals(
                char_states=layer2_init.get("char_states", {}),
                characters=priv_data.get("characters", []),
                event_name=intro_events[0].get("name", ""),
                curr_stage=1,
            )

        # 초기화 후 변경된 char_states + thumbnail을 한 번에 기록
        session_update: dict = {"layer2_state.char_states": layer2_init.get("char_states", {})}
        thumbnail_url = pub_data.get("thumbnail_url")
        if thumbnail_url:
            session_update["current_scene.background_image_url"] = thumbnail_url
            first_scene["background_image_url"] = thumbnail_url
        self._session_ref(session_id).update(session_update)

        self._increment_play_stats(uid, content_id, is_new_session=True)

        layer2_after = session_doc["layer2_state"]
        return {
            "session_id": session_id,
            "slot": req.slot,
            "is_new": True,
            "first_scene": first_scene,
            "char_states": layer2_after.get("char_states", {}),
            "debug": {
                "world_state": layer2_after.get("world_state", {}),
            },
        }

    # ── 멀티: 참여 ────────────────────────────────────────────
    def join_game(self, uid: str, req: JoinSessionRequest) -> dict:
        from google.cloud.firestore import ArrayUnion
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict()
        if not session_data:
            raise ValueError("Session not found")
        if session_data.get("session_type") != SessionType.MULTI.value:
            raise ValueError("싱글 세션에는 참여할 수 없습니다.")
        if session_data.get("lobby_status") != "lobby":
            raise ValueError("이미 시작된 세션에는 참여할 수 없습니다.")
        if uid in session_data.get("players", []):
            raise ValueError("이미 참여 중인 세션입니다.")
        max_players = session_data.get("max_players", 1)
        if len(session_data.get("players", [])) >= max_players:
            raise ValueError(f"세션 정원({max_players}명)이 가득 찼습니다.")

        session_ref.update({
            "players": ArrayUnion([uid]),
            f"layer2_state.party_states.{uid}": {
                "consecutive": {"last_type": None, "count": 0, "risk_modifier": 1.0, "change_modifier": 1.0},
            },
            "updated_at": _now(),
        })

        pub_data = self._content_pub_ref(session_data["content_id"]).get().to_dict() or {}
        players_after = session_data.get("players", []) + [uid]
        logger.info(f"Player joined multi session: uid={uid}, session={req.session_id}")
        return {
            "session_id": req.session_id,
            "lobby_status": "lobby",
            "host_uid": session_data.get("host_uid"),
            "players": players_after,
            "max_players": max_players,
            "content_id": session_data["content_id"],
            "content_title": pub_data.get("title", ""),
            "conflict_resolution": session_data.get("conflict_resolution", "host"),
        }

    # ── 멀티: 게임 시작 (호스트) ───────────────────────────────
    async def ready_game(self, uid: str, req: MultiReadyRequest) -> dict:
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict()
        if not session_data:
            raise ValueError("Session not found")
        if session_data.get("host_uid") != uid:
            raise PermissionError("호스트만 게임을 시작할 수 있습니다.")
        if session_data.get("session_type") != SessionType.MULTI.value:
            raise ValueError("멀티 세션이 아닙니다.")
        if session_data.get("lobby_status") != "lobby":
            raise ValueError("이미 시작된 세션입니다.")
        players = session_data.get("players", [])
        if len(players) < 2:
            raise ValueError("게임 시작에 최소 2명이 필요합니다.")

        content_id = session_data["content_id"]
        pub_data, priv_data = self._load_content(content_id)

        session_ref.update({
            "lobby_status": "playing",
            "scene_status": SceneStatus.PROCESSING.value,
            "updated_at": _now(),
        })

        layer2_state = session_data.get("layer2_state", {})
        first_scene = await self._generate_scene(
            session_id=req.session_id,
            content_id=content_id,
            pub_data=pub_data,
            priv_data=priv_data,
            layer2_state=layer2_state,
            temp_cache=layer2_state.get("temp_char_cache", {}),
            is_custom=True,
            choice_text=None,
            game_language=session_data.get("game_language", "ko"),
        )

        self._increment_play_stats(uid, content_id, is_new_session=True)

        thumbnail_url = pub_data.get("thumbnail_url")
        if thumbnail_url:
            first_scene["background_image_url"] = thumbnail_url

        logger.info(f"Multi game started: session={req.session_id}, players={players}")
        return {
            "session_id": req.session_id,
            "lobby_status": "playing",
            "players": players,
            "first_scene": first_scene,
            "char_states": layer2_state.get("char_states", {}),
        }

    # ── 다음 장면 ────────────────────────────────────────────
    async def next_scene(self, uid: str, req: GameNextRequest) -> dict:
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict()
        if not session_data:
            raise ValueError("Session not found")
        if uid not in session_data.get("players", []) and session_data.get("host_uid") != uid:
            raise PermissionError("Not your session")
        if session_data.get("lobby_status", "playing") == "lobby":
            raise ValueError("게임이 아직 시작되지 않았습니다. 호스트가 /game/ready를 호출해야 합니다.")
        content_id = session_data["content_id"]

        # choice_id, custom_text 모두 없으면 AI 호출 없이 현재 장면 재반환
        if req.choice_id is None and not req.custom_text:
            layer2 = session_data.get("layer2_state", {})
            current_scene = session_data.get("current_scene") or {}
            return {
                **current_scene,
                "situation": current_scene.get("situation") or "",
                "dialogue": current_scene.get("dialogue") or "",
                "scene_status": session_data.get("scene_status", SceneStatus.READY.value),
                "background_image_url": current_scene.get("background_image_url"),
                "coin_spent": 0,
                "coin_balance": self._get_coin_balance(uid),
                "should_show_rating": False,
                "turn_count": layer2.get("turn_count", 0),
                "char_states": layer2.get("char_states", {}),
                "bgm_hint": current_scene.get("bgm_hint"),
                "sfx_hints": current_scene.get("sfx_hints", []),
                "tts_configs": [],
                "debug": {"world_state": layer2.get("world_state", {})},
            }

        # 통합 행동 라우팅 — 싱글/멀티 공통 진입점
        _action = PlayerAction(
            uid=uid,
            choice_id=req.choice_id,
            custom_text=req.custom_text,
        )
        _game_session = GameSession.model_validate({
            **session_data,
            "session_type": session_data.get("session_type", SessionType.SINGLE.value),
            "players": session_data.get("players") or [uid],
        })
        _resolved = self.session_manager.apply_action(_game_session, uid, _action)
        if _resolved is None:
            # 멀티: 행동이 큐에 저장됨, 다른 플레이어 대기 중
            return {
                "status": "waiting",
                "message": "다른 플레이어의 제출을 기다리는 중입니다.",
                "coin_spent": 0,
                "coin_balance": self._get_coin_balance(uid),
            }

        pub_data, priv_data = self._load_content(content_id)
        layer2 = session_data.get("layer2_state", {})

        choice_text = None
        is_custom = True
        selected_choice_type = None
        coin_tx = None
        coin_spent = 0

        selected_estimated_change: int = 10
        selected_estimated_risk: int = 10
        if _resolved.choice_id is not None:
            current = session_data.get("current_scene", {})
            for c in current.get("choices", []):
                if c.get("id") == _resolved.choice_id:
                    is_custom = c.get("is_custom", False)
                    choice_text = c.get("text")
                    selected_choice_type = c.get("choice_type")
                    selected_estimated_change = c.get("estimated_change") or (
                        0 if c.get("choice_type") == "move" else 10
                    )
                    selected_estimated_risk = c.get("estimated_risk") or (
                        0 if c.get("choice_type") == "move" else 10
                    )
                    break

        choice_text = _resolved.custom_text if is_custom else choice_text

        if choice_text is None and not is_custom:
            current_scene = session_data.get("current_scene") or {}
            return {
                **current_scene,
                "situation": current_scene.get("situation") or "",
                "dialogue": current_scene.get("dialogue") or "",
                "scene_status": session_data.get("scene_status", SceneStatus.READY.value),
                "background_image_url": current_scene.get("background_image_url"),
                "coin_spent": 0,
                "coin_balance": self._get_coin_balance(uid),
                "should_show_rating": False,
                "turn_count": layer2.get("turn_count", 0),
                "char_states": layer2.get("char_states", {}),
                "bgm_hint": current_scene.get("bgm_hint"),
                "sfx_hints": current_scene.get("sfx_hints", []),
                "tts_configs": [],
                "debug": {"world_state": layer2.get("world_state", {})},
            }

        if is_custom or _resolved.choice_id is not None:
            coin_amount = CUSTOM_TEXT_COIN_COST if is_custom else TEXT_COIN_COST
            tx_type = TransactionType.CUSTOM_TEXT if is_custom else TransactionType.TEXT
            try:
                coin_tx = self.credit.apply_coin(
                    uid=uid, amount=-coin_amount, tx_type=tx_type, content_id=content_id,
                )
                coin_spent = coin_amount
            except ValueError:
                raise ValueError("Insufficient coin balance")

        session_ref.update({
            "scene_status": SceneStatus.PROCESSING.value,
            "updated_at": _now(),
        })

        req_type = RequestType.GAME_NEXT
        try:
            self.monitor.check_limit(uid, req_type)
        except ValueError as e:
            raise ValueError(str(e))

        try:
            temp_cache = layer2.get("temp_char_cache", {})
            scene = await self._generate_scene(
                session_id=req.session_id,
                content_id=content_id,
                pub_data=pub_data,
                priv_data=priv_data,
                layer2_state=layer2,
                temp_cache=temp_cache,
                is_custom=is_custom,
                choice_text=choice_text,
                game_language=session_data.get("game_language", "ko"),
                player_nickname=session_data.get("player_nickname", ""),
                is_multiplayer=session_data.get("max_players", 1) > 1,
            )

            state_changes = scene.pop("state_changes", {})
            title_to_canonical: dict[str, str] = {}
            char_id_to_name: dict[str, str] = {}
            for _c in priv_data.get("characters", []):
                _s = _c.get("static") or {}
                _name = _s.get("name", "")
                _cid = _c.get("character_id", "")
                if _cid:
                    char_id_to_name[_cid] = _name or _cid
                if _name:
                    for _t in (_s.get("titles") or []):
                        title_to_canonical[_t] = _name
            stage_advances = self.story_manager.apply_state_changes(
                layer2, state_changes,
                events=priv_data.get("events", []),
                title_to_canonical=title_to_canonical,
                estimated_change=selected_estimated_change,
                estimated_risk=selected_estimated_risk,
                actor_id=uid,
                char_id_to_name=char_id_to_name,
            )

            if stage_advances:
                await self._process_stage_advances(
                    layer2=layer2,
                    scene=scene,
                    priv_data=priv_data,
                    stage_advances=stage_advances,
                    events_info={e.get("event_id", ""): e for e in priv_data.get("events", [])},
                    history_so_far=layer2.get("choices_history", []),
                )

            effective_type = "custom" if _resolved.custom_text else selected_choice_type
            self.story_manager.update_consecutive(layer2, uid, effective_type)

            turn = layer2.get("turn_count", 0) + 1
            history = layer2.get("choices_history", [])
            history.append({
                "turn": turn,
                "situation": scene.get("situation", ""),
                "user_action": choice_text or "",
                "ai_understood": scene.get("ai_understood", ""),
            })

            audio_settings = priv_data.get("audio_settings", {})
            bgm_hint = self._compute_bgm_hint(audio_settings, layer2, scene)
            sfx_hints = self._compute_sfx_hints(stage_advances, _resolved.custom_text, audio_settings)
            tts_configs = self._compute_tts_configs(priv_data, layer2, scene)

            session_ref.update({
                "layer2_state.turn_count": turn,
                "layer2_state.choices_history": history[-20:],
                "layer2_state.char_states": layer2.get("char_states", {}),
                "layer2_state.world_state": layer2.get("world_state", {}),
                f"layer2_state.party_states.{uid}.consecutive": (
                    layer2.get("party_states", {}).get(uid, {}).get("consecutive", {})
                ),
                "current_scene.bgm_hint": bgm_hint,
                "current_scene.sfx_hints": sfx_hints,
                "scene_status": SceneStatus.READY.value,
                "updated_at": _now(),
            })

            self._increment_play_stats(uid, content_id, is_new_session=False)
            self.monitor.record_usage(uid, req_type)
            self.monitor.log_request(uid, req_type, success=True, content_id=content_id)

            should_show_rating = self._should_show_rating(req.session_id, uid, content_id, turn, pub_data, layer2)
            coin_balance = coin_tx["balance_after"]

            debug_world = layer2.get("world_state", {})
            return {
                **scene,
                "coin_spent": coin_spent,
                "coin_balance": coin_balance,
                "should_show_rating": should_show_rating,
                "turn_count": turn,
                "char_states": layer2.get("char_states", {}),
                "bgm_hint": bgm_hint,
                "sfx_hints": sfx_hints,
                "tts_configs": tts_configs,
                "debug": {
                    "world_state": debug_world,
                    "state_changes": state_changes,
                    "stage_advances": [
                        {"event_id": eid, "prev_stage": ps, "curr_stage": cs}
                        for eid, ps, cs in stage_advances
                    ],
                },
            }

        except Exception as e:
            self.monitor.log_request(uid, req_type, success=False, content_id=content_id)
            if coin_tx:
                try:
                    self.credit.apply_coin(
                        uid=uid, amount=coin_spent,
                        tx_type=TransactionType.CUSTOM_TEXT_REFUND,
                        content_id=content_id,
                    )
                except Exception as re:
                    logger.error(f"Coin rollback failed: {re}")
            session_ref.update({
                "scene_status": SceneStatus.ERROR.value,
                "updated_at": _now(),
            })
            raise


    # ── 힌트 (1코인) ────────────────────────────────────────────
    async def request_hint(self, uid: str, req: HintRequest) -> dict:
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict() or {}
        if not session_data:
            raise ValueError("Session not found")
        if uid not in session_data.get("players", []) and session_data.get("host_uid") != uid:
            raise PermissionError("Not your session")
        content_id = session_data["content_id"]

        current_scene = session_data.get("current_scene", {})
        target_choice = next(
            (c for c in current_scene.get("choices", []) if c.get("id") == req.choice_id),
            None,
        )
        if not target_choice:
            raise ValueError("Choice not found")

        try:
            hint_coin_tx = self.credit.apply_coin(
                uid=uid,
                amount=-HINT_COIN_COST,
                tx_type=TransactionType.HINT,
                content_id=content_id,
            )
        except ValueError:
            raise ValueError("Insufficient coin balance")

        _, priv_data = self._load_content(content_id)
        layer2 = session_data.get("layer2_state", {})

        try:
            system_prompt, user_msg = self.context_builder.build_hint_prompt(
                choice=target_choice,
                layer2_state=layer2,
                content_context=priv_data.get("context", ""),
                game_language=session_data.get("game_language", "ko"),
            )
            hint_data = await self.ai_service.generate_hint(system_prompt, user_msg)
        except Exception:
            self.credit.apply_coin(
                uid=uid, amount=HINT_COIN_COST,
                tx_type=TransactionType.HINT_REFUND,
                content_id=content_id,
            )
            raise

        return {
            "hint": hint_data.get("hint", ""),
            "coin_spent": HINT_COIN_COST,
            "coin_balance": hint_coin_tx["balance_after"],
        }

    # ── 게임 종료 ────────────────────────────────────────────
    async def end_game(self, uid: str, req: EndGameRequest) -> dict:
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict() or {}
        if not session_data:
            raise ValueError("Session not found")
        if uid not in session_data.get("players", []) and session_data.get("host_uid") != uid:
            raise PermissionError("Not your session")
        content_id = session_data["content_id"]

        _, priv_data = self._load_content(content_id)
        layer2 = session_data.get("layer2_state", {})

        result = self.story_manager.calculate_match_rate(layer2, priv_data)
        session_ref.update({"status": "completed", "updated_at": _now()})
        return result

    # ── 내부 헬퍼 ────────────────────────────────────────────
    def _load_content(self, content_id: str) -> tuple[dict, dict]:
        pub = self._content_pub_ref(content_id).get()
        if not pub.exists:
            raise ValueError("Content not found")
        pub_data = pub.to_dict()
        if pub_data.get("is_hidden"):
            raise ValueError("Content is hidden")
        priv = self._content_priv_ref(content_id).get()
        if not priv.exists:
            raise ValueError("Content data not found")
        priv_data = priv.to_dict()
        from app.services.content_service import _download_context_from_storage
        priv_data["context"] = _download_context_from_storage(priv_data.get("context_storage_url", ""))
        return pub_data, priv_data

    def _build_memory_summary(self, layer2_state: dict) -> str:
        """규칙 기반 메모리 요약. AI 호출 없음."""
        parts: list[str] = []

        char_states = layer2_state.get("char_states", {})
        rel_changes: list[str] = []
        for name, state in char_states.items():
            for other, val in state.get("relationships", {}).items():
                if isinstance(val, dict):
                    parts_rel = []
                    for key in ("호의", "악의", "신뢰", "두려움"):
                        v = val.get(key, 0)
                        if v != 0:
                            parts_rel.append(f"{key}{v}")
                    if parts_rel:
                        rel_changes.append(f"{name}↔{other}: " + ", ".join(parts_rel))
        if rel_changes:
            parts.append("관계변화: " + " / ".join(rel_changes[:5]))

        world_state = layer2_state.get("world_state", {})

        events_state = world_state.get("events", {})
        active_ids = world_state.get("active_event_ids", [])
        if active_ids and events_state:
            active_strs = []
            for eid in active_ids[:3]:
                stage = events_state.get(eid, {}).get("stage", 0.0)
                from app.services.story_manager import STAGE_NAMES
                stage_idx = int(stage)
                stage_name = STAGE_NAMES[stage_idx] if 0 <= stage_idx < len(STAGE_NAMES) else str(stage)
                active_strs.append(f"{eid}({stage_name})")
            if active_strs:
                parts.append("진행중 사건: " + ", ".join(active_strs))
        history = layer2_state.get("choices_history", [])
        recent = history[-2:] if len(history) >= 2 else history
        turn_lines: list[str] = []
        for h in recent:
            situation = str(h.get("situation", ""))[:40]
            action = str(h.get("user_action", ""))[:30]
            turn_lines.append(f"[{h.get('turn')}턴] {situation} → {action}")
        if turn_lines:
            parts.append("최근 2턴:\n  " + "\n  ".join(turn_lines))

        return "\n".join(parts)

    async def _process_stage_advances(
        self,
        layer2: dict,
        scene: dict,
        priv_data: dict,
        stage_advances: list[tuple],
        events_info: dict,
        history_so_far: list[dict],
    ) -> None:
        """stage 변경 후 공통 처리 — layer2 in-place 변경.
        사건별로: 요약(항상), 유사도(stage=6), 씬 캐릭터 목표를 각각 호출.
        """
        import asyncio

        scene_char_names = [
            c.get("name") or (c.get("static") or {}).get("name", "")
            for c in scene.get("characters_on_scene", [])
        ] or list(layer2.get("char_states", {}).keys())

        async def _advance_one(event_id: str, prev_stage: int, curr_stage: int) -> None:
            event_info = events_info.get(event_id, {})
            event_name = event_info.get("name", event_id)
            ev_state = layer2.setdefault("world_state", {}).setdefault("events", {}).setdefault(event_id, {})

            summary = await self._generate_stage_summary(event_name, prev_stage, curr_stage, history_so_far)
            if summary:
                ev_state["stage_summary"] = summary
                ev_state["similarity"] = await self._generate_event_similarity(
                    event_name=event_name,
                    event_description=event_info.get("description", ""),
                    stage_summary=summary,
                )

            await self._update_char_goals(
                char_states=layer2.get("char_states", {}),
                characters=priv_data.get("characters", []),
                event_name=event_name,
                curr_stage=curr_stage,
                target_names=[n for n in scene_char_names if n],
            )

        await asyncio.gather(*[_advance_one(eid, ps, cs) for eid, ps, cs in stage_advances])

    async def _generate_stage_summary(
        self,
        event_name: str,
        prev_stage: int,
        curr_stage: int,
        history: list[dict],
    ) -> str:
        import json, re
        from app.services.story_manager import STAGE_NAMES
        prev_name = STAGE_NAMES[prev_stage] if 0 <= prev_stage < len(STAGE_NAMES) else str(prev_stage)
        curr_name = STAGE_NAMES[curr_stage] if 0 <= curr_stage < len(STAGE_NAMES) else str(curr_stage)
        history_text = "\n".join(
            f"[{h.get('turn')}턴] {str(h.get('situation', ''))[:60]} → {str(h.get('user_action', ''))[:40]}"
            for h in history[-5:]
        )
        prompt = (
            f"비주얼 노벨 게임의 장면 요약자입니다.\n"
            f"사건 [{event_name}]의 단계가 {prev_name} → {curr_name}로 전환되었습니다.\n"
            f"아래 최근 진행 내용을 읽고 이번 단계의 핵심을 500자 이내로 간결하게 요약하세요.\n\n"
            f"최근 진행:\n{history_text or '(없음)'}\n\n"
            f'반드시 JSON만 반환: {{"summary": "요약 내용 (500자 이내)"}}'
        )
        try:
            raw = await self.ai_service.generate_summary(prompt)
            match = re.search(r'\{.*\}', raw, re.DOTALL)
            if match:
                return str(json.loads(match.group()).get("summary", ""))[:500]
        except Exception as e:
            logger.warning(f"Stage summary generation failed for {event_name}: {e}")
        return ""

    async def _generate_event_similarity(
        self,
        event_name: str,
        event_description: str,
        stage_summary: str,
    ) -> float:
        import json, re
        prompt = (
            f"사건 [{event_name}]이 종결되었습니다.\n"
            f"원작 사건 설명: {event_description or '(설명 없음)'}\n"
            f"실제 진행 내용 요약:\n{stage_summary or '진행 내용 없음'}\n\n"
            f"원작 설명과 실제 진행 내용의 일치도를 0-100 정수로 평가하세요.\n"
            f'반드시 JSON만 반환: {{"similarity": 85}}'
        )
        try:
            raw = await self.ai_service.generate_summary(prompt)
            match = re.search(r'\{.*\}', raw, re.DOTALL)
            if match:
                return max(0.0, min(100.0, float(json.loads(match.group()).get("similarity", 0))))
        except Exception as e:
            logger.warning(f"Event similarity evaluation failed for {event_name}: {e}")
        return 0.0


    async def _update_char_goals(
        self,
        char_states: dict,
        characters: list[dict],
        event_name: str,
        curr_stage: int,
        target_names: list[str] | None = None,
    ) -> None:
        """전체 캐릭터의 goals/plans/tasks를 단일 AI 호출로 생성."""
        import json, re
        from app.services.story_manager import STAGE_NAMES

        stage_label = STAGE_NAMES[curr_stage] if 0 <= curr_stage < len(STAGE_NAMES) else str(curr_stage)
        char_map = {(c.get("static") or {}).get("name", ""): c for c in characters}
        names = [n for n in (target_names if target_names else list(char_states.keys())) if n]
        if not names:
            return

        chars_info = []
        for name in names:
            char = char_map.get(name)
            if not char:
                continue
            b = char.get("behavioral") or {}
            chars_info.append({
                "name": name,
                "background": b.get("background", ""),
                "values": b.get("values", ""),
                "desires": b.get("desires", ""),
                "restrictions": b.get("restrictions", ""),
            })
        if not chars_info:
            return

        char_schema = ", ".join(f'"{c["name"]}": {{"goals": "...", "plans": "...", "tasks": "..."}}' for c in chars_info)
        prompt = (
            f"사건 [{event_name}], 단계 [{stage_label}] 기준으로 각 캐릭터의 현재 목표/방법/할일을 작성하라.\n"
            "goals: 지금 가장 원하는 것 / plans: 그것을 위한 방법 / tasks: 당장 해야 할 행동 (각 50자 이내 한국어)\n\n"
            f"캐릭터 정보:\n{json.dumps(chars_info, ensure_ascii=False)}\n\n"
            f'반드시 JSON만 반환: {{{char_schema}}}'
        )
        try:
            raw = await self.ai_service.generate_summary(prompt, max_output_tokens=4096, max_chars=0)
            data = _parse_json(raw)
            if not data:
                return
            for name, goals_data in data.items():
                if not isinstance(goals_data, dict):
                    continue
                state = char_states.setdefault(name, {})
                state["goals"] = str(goals_data.get("goals", ""))[:100]
                state["plans"] = str(goals_data.get("plans", ""))[:100]
                state["tasks"] = str(goals_data.get("tasks", ""))[:100]
        except Exception as e:
            logger.warning(f"char goals update failed: {e}")

    def _compute_bgm_hint(self, audio_settings: dict, layer2: dict, scene: dict) -> dict | None:
        if not audio_settings:
            return None
        world = layer2.get("world_state", {})

        event_bgm = audio_settings.get("event_bgm", {})
        for eid in world.get("active_event_ids", []):
            if eid in event_bgm:
                return {"track_type": "event", "url": event_bgm[eid]["url"], "action": "play"}

        char_bgm = audio_settings.get("character_bgm", {})
        _mood_map = {
            "happy": "희", "joy": "희", "excited": "희",
            "angry": "노", "rage": "노", "hostile": "노",
            "sad": "애", "sorrow": "애", "grief": "애",
            "neutral": "락", "calm": "락", "content": "락",
        }
        for char in scene.get("characters_on_scene", []):
            cid = char.get("character_id", "")
            mood = (char.get("current_state") or {}).get("mood", "neutral")
            emotion_key = _mood_map.get(mood, mood)
            if cid in char_bgm and emotion_key in char_bgm[cid]:
                return {"track_type": "character", "url": char_bgm[cid][emotion_key]["url"], "action": "play"}

        theme = audio_settings.get("theme_bgm")
        if theme:
            return {"track_type": "theme", "url": theme["url"], "action": "play"}

        return None

    def _compute_sfx_hints(
        self,
        stage_advances: list,
        custom_text: str | None,
        audio_settings: dict | None = None,
    ) -> list[dict]:
        # priority: 종료(success) > 위기(tension) > 자유입력(free_input) > 기본 선택지(select)
        has_success = any(curr_stage == 6 for _, _, curr_stage in stage_advances)
        has_tension = any(curr_stage >= 3 for _, _, curr_stage in stage_advances)

        if has_success:
            key = "success"
        elif has_tension:
            key = "tension"
        elif custom_text:
            key = "free_input"
        else:
            key = "select"

        entry: dict = {"hint": key}
        overrides = (audio_settings or {}).get("sfx_overrides", {})
        override = overrides.get(key)
        if override:
            url = override.get("url") if isinstance(override, dict) else getattr(override, "url", None)
            if url:
                entry["url"] = url
        return [entry]

    def _compute_tts_configs(self, priv_data: dict, layer2: dict, scene: dict) -> list[dict]:
        char_map = {c["character_id"]: c for c in priv_data.get("characters", [])}
        char_states = layer2.get("char_states", {})
        configs = []
        for char_on_scene in scene.get("characters_on_scene", []):
            cid = char_on_scene.get("character_id", "")
            char = char_map.get(cid, {})
            static = char.get("static") if isinstance(char, dict) else getattr(char, "static", None)
            voice = None
            if isinstance(static, dict):
                voice = static.get("voice_profile")
            elif static:
                vp = getattr(static, "voice_profile", None)
                if vp:
                    voice = vp.model_dump() if hasattr(vp, "model_dump") else dict(vp)
            configs.append({
                "character_id": cid,
                "text": scene.get("dialogue", ""),
                "voice_profile": voice,
                "emotion": (char_on_scene.get("current_state") or {}).get("mood", "neutral"),
            })
        return configs

    def _scene_cache_key(
        self, session_id: str, turn_count: int,
        choice_text: Optional[str],
    ) -> str:
        raw = (choice_text or "")
        h = hashlib.sha256(raw.encode()).hexdigest()[:16]
        return f"scene_cache:{session_id}:{turn_count}:{h}"

    def _get_scene_cache(self, cache_key: str) -> dict | None:
        doc = self.db.collection(SCENE_CACHE_COLLECTION).document(cache_key).get()
        if not doc.exists:
            return None
        data = doc.to_dict()
        expires_at = data.get("expires_at")
        if expires_at and expires_at < _now():
            return None
        return data.get("scene")

    def _set_scene_cache(self, cache_key: str, scene: dict) -> None:
        self.db.collection(SCENE_CACHE_COLLECTION).document(cache_key).set({
            "scene": scene,
            "expires_at": _now() + timedelta(seconds=SCENE_CACHE_TTL_SECONDS),
            "created_at": _now(),
        })

    async def _generate_scene(
        self,
        session_id: str,
        content_id: str,
        pub_data: dict,
        priv_data: dict,
        layer2_state: dict,
        temp_cache: dict,
        is_custom: bool,
        choice_text: Optional[str],
        game_language: str = "ko",
        player_nickname: str = "",
        is_multiplayer: bool = False,
    ) -> dict:
        turn_count = layer2_state.get("turn_count", 0)

        cache_key = None
        if turn_count > 0 and not is_custom:
            cache_key = self._scene_cache_key(session_id, turn_count, choice_text)
            cached = self._get_scene_cache(cache_key)
            if cached is not None:
                logger.info(f"Scene cache hit: {cache_key}")
                result = dict(cached)
                result["state_changes"] = {}
                return result

        memory_summary: Optional[str] = None
        if turn_count > 0:
            summary = self._build_memory_summary(layer2_state)
            if summary.strip():
                memory_summary = summary

        world_state_for_rag = layer2_state.get("world_state", {})
        active_event_ids_rag = world_state_for_rag.get("active_event_ids", [])
        possible_event_ids_rag = world_state_for_rag.get("possible_event_ids", [])

        rag_chunks = await self.rag_service.compute_event_weights(
            possible_event_ids=possible_event_ids_rag,
            events=priv_data.get("events", []),
            world_state=world_state_for_rag,
            char_states=layer2_state.get("char_states", {}),
            active_event_ids=active_event_ids_rag,
        )

        # active + possible 사건의 씬 청크 (현재 stage 근접 순)
        events_state = world_state_for_rag.get("events", {})
        current_stage = float(max(
            (events_state.get(eid, {}).get("stage", 1) for eid in active_event_ids_rag),
            default=1,
        ))
        scene_chunks = await self.rag_service.fetch_scene_chunks(
            content_id=content_id,
            event_ids=active_event_ids_rag + possible_event_ids_rag,
            current_stage=current_stage,
        )
        # offset/size → 원본 context 텍스트 복원
        context_text = priv_data.get("context", "")
        if context_text and scene_chunks:
            for chunk in scene_chunks:
                off = chunk.get("offset", 0)
                sz = chunk.get("size", 0)
                if sz > 0:
                    chunk["text"] = context_text[off:off + sz]

        system_prompt, user_msg = self.context_builder.build_game_prompt(
            characters=priv_data.get("characters", []),
            background=priv_data.get("background", {}),
            is_adult=pub_data.get("is_adult", False),
            layer2_state=layer2_state,
            events=priv_data.get("events", []),
            choice_text=choice_text,
            scene_chunks=scene_chunks,
            memory_summary=memory_summary,
            game_rules=priv_data.get("game_rules", ""),
            scenes_meta=priv_data.get("scenes", []),
            game_language=game_language,
            player_nickname=player_nickname,
            is_multiplayer=is_multiplayer,
        )

        scene_data = await self.ai_service.generate_scene(system_prompt, user_msg)
        scene_data["scene_id"] = str(uuid.uuid4())[:8]
        scene_data["status"] = SceneStatus.READY.value

        content_char_ids = [
            c.get("character_id", "") for c in priv_data.get("characters", [])
        ]
        scene_data = self.temp_char.resolve_scene_characters(
            scene_data=scene_data,
            content_character_ids=content_char_ids,
            session_temp_cache=temp_cache,
        )

        state_changes = scene_data.pop("state_changes", {})

        if len(temp_cache) > 50:
            temp_cache = dict(list(temp_cache.items())[-50:])
            layer2_state["temp_char_cache"] = temp_cache

        saved_cache = layer2_state.get("temp_char_cache", {})
        if temp_cache != saved_cache:
            self._session_ref(session_id).update({
                "layer2_state.temp_char_cache": temp_cache,
            })

        self._session_ref(session_id).update({
            "current_scene": scene_data,
            "scene_status": SceneStatus.READY.value,
            "updated_at": _now(),
        })

        if cache_key is not None:
            try:
                self._set_scene_cache(cache_key, dict(scene_data))
            except Exception as e:
                logger.warning(f"Scene cache write failed: {e}")

        scene_data["state_changes"] = state_changes
        return scene_data

    def _should_show_rating(self, session_id: str, uid: str, content_id: str, turn: int, pub_data: dict, layer2: dict) -> bool:
        try:
            if not pub_data.get("ratings_enabled", False):
                return False
            review_ref = (
                self.db.collection("ratings")
                .document(content_id)
                .collection("reviews")
                .document(uid)
            )
            if review_ref.get().exists:
                return False
            popup_count = layer2.get("rating_popup_count", 0)
            if popup_count >= 3:
                return False
            thresholds = [5, 15, 25]
            threshold = thresholds[popup_count] if popup_count < len(thresholds) else 999
            if turn >= threshold:
                if popup_count == 0:
                    started_at = layer2.get("session_started_at")
                    if started_at and isinstance(started_at, datetime):
                        if (_now() - started_at).total_seconds() < 60:
                            return False
                self._session_ref(session_id).update({
                    "layer2_state.rating_popup_count": popup_count + 1
                })
                return True
        except Exception as e:
            logger.warning(f"Rating popup check failed: {e}")
        return False

    def _get_coin_balance(self, uid: str) -> int:
        try:
            data = self.db.collection("users").document(uid).get().to_dict() or {}
            return data.get("credits", {}).get("coin", 0)
        except Exception:
            return 0

    def _increment_play_stats(self, uid: str, content_id: str, is_new_session: bool = False) -> None:
        try:
            pub_ref = self._content_pub_ref(content_id)
            play_ref = (
                self.db.collection("plays")
                .document(content_id)
                .collection("users")
                .document(uid)
            )
            is_first_play = not play_ref.get().exists
            if is_first_play:
                play_ref.set({"uid": uid, "first_played_at": _now()})
            updates = {"plays_today": Increment(1), "updated_at": _now()}
            if is_new_session:
                updates["play_count"] = Increment(1)
            if is_first_play:
                updates["unique_user_count"] = Increment(1)
                updates["new_users_today"] = Increment(1)
            pub_ref.update(updates)

            # if is_new_session or is_first_play:
            #     author_uid = (pub_ref.get().to_dict() or {}).get("author_uid", "")
            #     if author_uid:
            #         from app.services.content_service import check_and_upgrade_creator_grade
            #         try:
            #             check_and_upgrade_creator_grade(author_uid, self.db)
            #         except Exception:
            #             pass
        except Exception as e:
            logger.warning(f"Play stats update failed: {e}")

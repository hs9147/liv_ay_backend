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
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional
import random
import re
import time
import uuid
import hashlib
import logging

from google.cloud.firestore import Client, Increment

from app.domains.content.services.content_helpers import load_content
from app.core.errors import AppError, AppPermissionError
from app.models.game import (
    GameStartRequest, GameNextRequest,
    JoinSessionRequest, MultiReadyRequest,
    HintRequest, EndGameRequest,
    GameScene, Layer2State, SceneStatus,
    GameSession, PlayerAction, SessionType,
)
from app.models.transaction import TransactionType
from app.shared.context_builder import ContextBuilder
from app.shared.vertex_ai_service import VertexAIService, ContentSafetyError
from app.shared.report_service import assert_not_banned, assert_not_banned_data, record_safety_ban
from app.domains.game.services.story_manager import StoryManager, build_id_to_name
from app.shared.credit_engine import CreditEngine
from app.domains.game.services.temp_char_service import TempCharService
from app.shared.monitor_service import MonitorService
from app.shared.rag_service import RagService
from app.shared.state_memory import StateMemory
from app.shared.context_metrics import context_size_fields
from app.domains.game.services.session_manager import SessionManager
from app.domains.commerce.services.settlement_service import SettlementService
from app.models.settlement import GEM_TO_COIN_RATE
from app.domains.content.services.scene_event_extract_service import _parse_json
from app.models.monitor import RequestType
from app.utils.state_utils import collect_stage_summaries

logger = logging.getLogger(__name__)

MAX_SLOTS = 3


def _get_save_slot_limit(user_data: dict) -> int:
    plan = user_data.get("subscription_plan", "free")
    grade = user_data.get("creator_grade", {})
    grade_name = grade.get("grade", "player") if isinstance(grade, dict) else str(grade)
    if plan == "pro" or grade_name == "pro_creator":
        return 10
    return MAX_SLOTS

TEXT_COIN_COST = 3
CUSTOM_TEXT_COIN_COST = 10
FREE_PLAY_COIN_COST = 5
HINT_COIN_COST = 2


# 응답 이후 백그라운드 후처리 태스크의 강한 참조 유지 (GC로 인한 중도 소멸 방지)
_BG_TASKS: set = set()


def _run_in_background(coro) -> None:
    """응답을 막지 않아도 되는 후처리를 이벤트 루프에 띄운다."""
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


class PhaseTimer:
    """턴 처리 구간별 소요 시간 계측. 성능 튜닝의 근거 데이터를 남기기 위한 것으로,
    mark()한 순서대로 직전 mark 이후 경과 시간을 ms 단위로 기록한다."""

    def __init__(self) -> None:
        self._start = time.perf_counter()
        self._last = self._start
        self.phases: list[tuple[str, int]] = []
        self.metadata: dict = {}

    def mark(self, name: str) -> None:
        now = time.perf_counter()
        self.phases.append((name, round((now - self._last) * 1000)))
        self._last = now

    def add_fields(self, fields: dict) -> None:
        """구간 시간 외 구조화 계측값을 같은 로그에 병합한다."""
        self.metadata.update(fields)

    def fields(self) -> dict:
        """Cloud Logging 구조화 필드(logger의 extra=로 전달).

        숫자를 메시지 문자열에만 남기면 Logs Explorer에서 필터·정렬만 되고
        평균/분위수 집계나 로그 기반 지표·알림을 붙일 수 없다. 필드로 내보내면
        jsonPayload.phaseMs.ai > 3000 같은 조건이 그대로 쓰인다."""
        return {
            "totalMs": round((time.perf_counter() - self._start) * 1000),
            "phaseMs": dict(self.phases),
            **self.metadata,
        }

    @staticmethod
    def render(timing: dict) -> str:
        """fields() 결과를 사람이 읽는 한 줄로. 메시지와 필드의 수치가 어긋나지
        않도록 같은 dict에서 만든다."""
        parts = " ".join(f"{name}={ms}" for name, ms in timing["phaseMs"].items())
        return f"total={timing['totalMs']}ms {parts}"


def rag_fields(free_play: bool) -> dict:
    """RAG 경로 판별자를 계측 로그용 필드로.

    벡터 검색은 자유 플레이에서만 돌고 그 외에는 Firestore 이벤트 기반 조회다.
    두 경로를 phaseMs.rag 한 이름으로 재면 값이 섞여 저장소 비교가 성립하지 않는다.
    실제로 첫 수집분(p50 183ms)은 전부 이벤트 경로였고 벡터 검색은 한 번도
    실행되지 않았는데, 로그만 봐서는 그 사실을 알 수 없었다."""
    if not free_play:
        return {"ragMode": "event"}
    from app.shared.vector_store import active_backend
    return {"ragMode": "vector", "vectorStore": active_backend()}


def coin_costs(free_play: bool = False) -> dict:
    """다음 행동 1회의 코인 단가(현재 free_play 상태 반영).
    클라이언트가 로컬 잔액으로 지불 가능 여부를 먼저 판단하는 데 쓴다."""
    return {
        "choice": FREE_PLAY_COIN_COST if free_play else TEXT_COIN_COST,
        "custom_text": CUSTOM_TEXT_COIN_COST,
        "hint": HINT_COIN_COST,
    }
SCENE_CACHE_TTL_SECONDS = 3600
SCENE_CACHE_COLLECTION = "scene_cache"
SCENE_CHUNK_BUDGET_CHARS = 1500  # anchor+adjacent 씬 청크 합산 글자수 예산

_EMOTION_DEFAULTS: dict[str, int] = {"희": 50, "노": 50, "애": 50, "락": 50}
_ENERGY_DEFAULTS: dict[str, int] = {"체력": 100, "이성": 100, "의지": 100}
_IMPAIRMENT_DEFAULTS: dict[str, int] = {"부상": 0, "스트레스": 0, "피로": 0}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _merge_char_link_state(
    layer2: dict, scene_data: dict, char_a_id: str, char_b_id: str,
) -> None:
    """temp→real 병합: A(단역)의 상태를 B(실제 캐릭터)에 합치고 씬 데이터에서 A→B 교체."""
    if char_a_id == char_b_id:
        return

    char_states: dict = layer2.setdefault("char_states", {})
    state_a: dict = dict(char_states.get(char_a_id) or {})
    state_b: dict = dict(char_states.get(char_b_id) or {})

    for stat_key, defaults in [
        ("emotion", _EMOTION_DEFAULTS),
        ("energy", _ENERGY_DEFAULTS),
        ("impairment", _IMPAIRMENT_DEFAULTS),
    ]:
        a_stat = state_a.get(stat_key) or {}
        b_stat = dict(state_b.get(stat_key) or {})
        for k, default_val in defaults.items():
            a_val = a_stat.get(k, default_val)
            if a_val != default_val:
                b_stat[k] = a_val
        state_b[stat_key] = b_stat

    rels_a: dict = dict(state_a.get("relationships") or {})
    rels_b: dict = dict(state_b.get("relationships") or {})
    for other_id, rel_val in rels_a.items():
        if other_id in (char_a_id, char_b_id):
            continue
        if other_id not in rels_b:
            rels_b[other_id] = rel_val
    rels_b.pop(char_a_id, None)
    rels_b.pop(char_b_id, None)
    state_b["relationships"] = rels_b

    for cid, state in char_states.items():
        if cid in (char_a_id, char_b_id):
            continue
        rels: dict = dict(state.get("relationships") or {})
        if char_a_id in rels:
            if char_b_id not in rels:
                rels[char_b_id] = rels.pop(char_a_id)
            else:
                rels.pop(char_a_id)
            state["relationships"] = rels

    state_b["revealed_secrets"] = list(
        set(state_a.get("revealed_secrets") or []) | set(state_b.get("revealed_secrets") or [])
    )

    char_states[char_b_id] = state_b
    char_states.pop(char_a_id, None)

    temp_title = ""
    for ch in (scene_data.get("characters_on_scene") or []):
        if ch.get("character_id") == char_a_id:
            temp_title = ((ch.get("temp_role") or {}).get("title") or "").strip()
            break
    if temp_title:
        for cid, state in char_states.items():
            if not state.get("is_protagonist"):
                continue
            rels = state.setdefault("relationships", {})
            b_rel = rels.get(char_b_id)
            if b_rel is None:
                rels[char_b_id] = {"호칭": temp_title}
            elif not (b_rel.get("호칭") or "").strip() or b_rel.get("호칭") == "미설정":
                b_rel["호칭"] = temp_title
            break

    chars_on_scene: list = list(scene_data.get("characters_on_scene") or [])
    new_on_scene: list = []
    for ch in chars_on_scene:
        if ch.get("character_id") == char_a_id:
            if not any(c.get("character_id") == char_b_id for c in new_on_scene):
                merged_ch = {k: v for k, v in ch.items() if k != "temp_role"}
                merged_ch["character_id"] = char_b_id
                new_on_scene.append(merged_ch)
        else:
            new_on_scene.append(ch)
    scene_data["characters_on_scene"] = new_on_scene

    for entry in scene_data.get("dialogue") or []:
        if entry.get("character_id") == char_a_id:
            entry["character_id"] = char_b_id
    for choice in scene_data.get("choices") or []:
        if choice.get("character_id") == char_a_id:
            choice["character_id"] = char_b_id
    for field in ("situation", "outcome_description"):
        val = scene_data.get(field)
        if val and isinstance(val, str) and char_a_id in val:
            scene_data[field] = val.replace(char_a_id, char_b_id)

    # 대화이력에서 temp_id → real_id 치환
    for entry in layer2.get("choices_history", []):
        for dlg in entry.get("dialogue") or []:
            if dlg.get("character_id") == char_a_id:
                dlg["character_id"] = char_b_id
            for tf in ("speech", "action"):
                tv = dlg.get(tf)
                if tv and isinstance(tv, str) and char_a_id in tv:
                    dlg[tf] = tv.replace(char_a_id, char_b_id)
        for npc_act in entry.get("npc_actions") or []:
            if npc_act.get("character_id") == char_a_id:
                npc_act["character_id"] = char_b_id
        for tf in ("outcome_description", "user_action"):
            tv = entry.get(tf)
            if tv and isinstance(tv, str) and char_a_id in tv:
                entry[tf] = tv.replace(char_a_id, char_b_id)


def _rating_eligible(db, content_id: str, uid: str, pub_data: dict) -> bool:
    """별점 요청 공통 게이트: 평가 활성 + 작가가 크리에이터/프로 크리에이터 + 아직 미평가일 때만 True.
    싱글(진행 중·종료)과 멀티(종료/퇴장)에서 동일하게 사용한다."""
    if not pub_data.get("ratings_enabled", False):
        return False
    author_uid = pub_data.get("author_uid", "")
    if not author_uid:
        return False
    author_data = db.collection("users").document(author_uid).get().to_dict() or {}
    grade = author_data.get("creator_grade", {})
    grade_name = grade.get("grade", "player") if isinstance(grade, dict) else str(grade)
    if grade_name not in ("creator", "pro_creator"):
        return False
    review_ref = (
        db.collection("ratings").document(content_id).collection("reviews").document(uid)
    )
    return not review_ref.get().exists


_JOSA_PAIRS: dict[str, tuple[str, str]] = {}
for _batchim, _no_batchim in (("은", "는"), ("이", "가"), ("을", "를"), ("과", "와"), ("아", "야"), ("으로", "로")):
    _JOSA_PAIRS[_batchim] = (_batchim, _no_batchim)
    _JOSA_PAIRS[_no_batchim] = (_batchim, _no_batchim)

# 호칭 미설정 시 기본 인칭대명사 (game_language별)
_DEFAULT_ADDRESS_TERM: dict[str, dict[str, str]] = {
    "ko": {"male": "그", "female": "그녀"},
    "en": {"male": "he", "female": "she"},
    "ja": {"male": "彼", "female": "彼女"},
    "zh": {"male": "他", "female": "她"},
}


def _label_from_temp_id(cid: str, game_language: str = "ko") -> str:
    """temp_{hint}_{gender}_{age}_{type} 형식의 canonical_id에서 표시 라벨 추출."""
    parts = cid.split("_", 2)  # ["temp", hint_gender_age_type...]
    if len(parts) < 2:
        return _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])["male"]
    remainder = parts[1]  # hint_gender_age_type
    hint = remainder.split("_")[0]
    if hint and hint != "stranger":
        return hint
    gender = "female" if "_female_" in cid else "male"
    return _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])[gender]


def _localized_title(pub_data: dict, lang: str) -> str:
    return (pub_data.get("title_i18n") or {}).get(lang) or pub_data.get("title", "")


def _localized_synopsis(pub_data: dict, lang: str) -> str:
    return (pub_data.get("synopsis_i18n") or {}).get(lang) or pub_data.get("synopsis", "")


def _select_josa(label: str, particle: str) -> str:
    """label 마지막 글자의 받침 유무에 따라 조사(은/는, 이/가, 을/를, 과/와, 으로/로)를 보정."""
    if not particle:
        return ""
    pair = _JOSA_PAIRS.get(particle)
    if not pair:
        return particle
    batchim_form, no_batchim_form = pair
    last = label[-1] if label else ""
    if not ("가" <= last <= "힣"):
        return particle
    jong = (ord(last) - 0xAC00) % 28
    if batchim_form == "으로":
        return "로" if jong in (0, 8) else "으로"
    return batchim_form if jong != 0 else no_batchim_form


_JOSA_PAREN_RE = re.compile(
    r"([가-힣])(으로|로|은|는|이|가|을|를|과|와)\s*[(（]\s*(으로|로|은|는|이|가|을|를|과|와)\s*[)）]"
)


def _normalize_josa(text: str) -> str:
    """AI가 출력한 이중 조사 병기(예: 철수을(를))를 앞 글자 받침에 맞춰 하나로 정규화.
    괄호 안팎이 같은 조사쌍일 때만 보정하고, 그 외 일반 괄호는 건드리지 않는다.
    이름 치환 이후에 호출해야 한다 (괄호 앞 글자가 표시 이름의 마지막 글자가 되도록)."""
    if not text:
        return text

    def _sub(m: re.Match) -> str:
        word_end, p1, p2 = m.group(1), m.group(2), m.group(3)
        pair = _JOSA_PAIRS.get(p1)
        if not pair or p2 not in pair:
            return m.group(0)
        return word_end + _select_josa(word_end, p1)

    return _JOSA_PAREN_RE.sub(_sub, text)


def _dlg_to_str(dialogue: list) -> str:
    """dialogue list를 메모리 요약용 짧은 문자열로 변환."""
    return " / ".join(
        f"{e.get('character_id','')}: {e.get('speech','')[:20]}" for e in (dialogue or [])[:2] if e.get("speech")
    )


def _dlg_entries_to_str(dialogue: list[dict], labels: dict[str, str]) -> str:
    """label 치환된 dialogue 엔트리 리스트를 구 구조 string으로 변환 (프론트 전송용)."""
    lines = []
    for e in dialogue:
        cid = e.get("character_id", "")
        speech = e.get("speech", "")
        action = e.get("action", "")
        display = labels.get(cid) or cid
        line = f"{display}: {speech}"
        if action:
            line += f" ({action})"
        lines.append(line)
    return "\n".join(lines)


def _weighted_npc_choice(choices: list) -> dict:
    """앞 선택지와 나머지의 확률 4:1로 순차 선택. n=2→80/20, n=3→80/16/4."""
    for choice in choices[:-1]:
        if random.random() < 4 / 5:
            return choice
    return choices[-1]


_SENTINEL = object()

_SAFETY_WARNING = "⚠️ 이전 선택으로 인해 부적절한 내용이 생성될 수 있어 장면이 조정되었습니다. 다른 선택지를 선택해 주세요."


def _safety_fallback_scene() -> dict:
    return {
        "situation": "잠시 정적이 흐른다.",
        "dialogue": [],
        "choices": [
            {"id": 1, "text": "주위를 둘러본다", "is_custom": False, "choice_type": "conservative", "estimated_change": 5, "estimated_risk": 5},
            {"id": 2, "text": "말을 건다", "is_custom": False, "choice_type": "progressive", "estimated_change": 15, "estimated_risk": 15},
            {"id": 3, "text": "이동한다", "is_custom": False, "choice_type": "move"},
        ],
        "characters_on_scene": [],
        "outcome_description": None,
        "state_changes": {},
        "warning_message": _SAFETY_WARNING,
    }


async def _update_char_goals_impl(
    ai_service,
    char_states: dict,
    characters: list[dict],
    event_name: str,
    curr_stage: int,
    target_ids: list[str] | None = None,
) -> None:
    """전체 캐릭터의 goals/plans를 단일 AI 호출로 생성. (싱글/멀티 공용)"""
    import json
    from app.domains.game.services.story_manager import STAGE_NAMES

    stage_label = STAGE_NAMES[curr_stage] if 0 <= curr_stage < len(STAGE_NAMES) else str(curr_stage)
    char_map_by_id = {c.get("character_id", ""): c for c in characters}
    target_cids = [cid for cid in (target_ids if target_ids else list(char_states.keys())) if cid]
    if not target_cids:
        return

    chars_info = []
    for cid in target_cids:
        char = char_map_by_id.get(cid)
        if not char:
            continue
        b = char.get("behavioral") or {}
        chars_info.append({
            "character_id": cid,
            "background": b.get("background", ""),
            "values": b.get("values", ""),
            "desires": b.get("desires", ""),
            "restrictions": b.get("restrictions", ""),
        })
    if not chars_info:
        return

    char_schema = ", ".join(f'"{c["character_id"]}": {{"goals": "...", "plans": "..."}}' for c in chars_info)
    prompt = (
        f"Based on event [{event_name}] at stage [{stage_label}], write each character's current goals and methods.\n"
        "goals: what they want most right now / plans: how they intend to get it (each within 50 characters), "
        "written in the same language as the character info.\n\n"
        f"Character info:\n{json.dumps(chars_info, ensure_ascii=False)}\n\n"
        f'Return JSON only, keyed by character_id: {{{char_schema}}}'
    )
    try:
        # 캐릭터당 goals/plans 각 50자 이내 + JSON 오버헤드 → 캐릭터 수 기준 산정
        max_tokens = min(1024 + 256 * len(chars_info), 8192)
        raw, _ = await ai_service.generate_summary(prompt, max_output_tokens=max_tokens, max_chars=0)
        data = _parse_json(raw)
        if not data:
            return
        for cid, goals_data in data.items():
            if not isinstance(goals_data, dict) or cid not in char_states:
                continue
            state = char_states[cid]
            state["goals"] = str(goals_data.get("goals", ""))[:100]
            state["plans"] = str(goals_data.get("plans", ""))[:100]
    except Exception as e:
        logger.warning(f"char goals update failed: {e}")


class GameService:
    def __init__(self, db: Client):
        self.db = db
        self.context_builder = ContextBuilder()
        self.ai_service = VertexAIService()
        self.story_manager = StoryManager()
        self.credit = CreditEngine(db)
        self.monitor = MonitorService(db)
        self.temp_char = TempCharService()
        self.rag_service = RagService(db)
        self.state_memory = StateMemory()
        self.session_manager = SessionManager(db)
        self.settlement = SettlementService(db)

    def _session_ref(self, session_id: str):
        return self.db.collection("gameSessions").document(session_id)

    def _delete_multi_instance(self, instance_id: str) -> None:
        ref = self.db.collection("multiInstances").document(instance_id)
        batch = self.db.batch()
        count = 0

        collections_to_delete = ["messages", "notifications", "turn_history", "display_scenes"]
        for col_name in collections_to_delete:
            for doc in ref.collection(col_name).list_documents():
                batch.delete(doc)
                count += 1
                if count == 500:
                    batch.commit()
                    batch = self.db.batch()
                    count = 0

        batch.delete(ref)
        batch.commit()

    def _content_priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _content_pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    @staticmethod
    def _world_state_debug(world_state: dict) -> dict:
        """디버그용 world_state 사본에 최상위 stage(진행 중인 사건의 최대 stage)를 추가."""
        events_state = world_state.get("events", {})
        active_event_ids = world_state.get("active_event_ids", [])
        stage = float(max(
            (events_state.get(eid, {}).get("stage", 0.0) for eid in active_event_ids),
            default=0.0,
        ))
        return {**world_state, "stage": stage}

    def _build_reload_debug(self, layer2: dict, priv_data: dict, current_scene: dict) -> dict:
        world_state = layer2.get("world_state", {})
        active_event_ids_set = set(world_state.get("active_event_ids", []))
        scenes_meta = priv_data.get("scenes", [])
        characters = priv_data.get("characters", [])
        prev_characters_on_scene = current_scene.get("characters_on_scene")
        chars_to_show = self.context_builder._resolve_active_characters(
            characters, active_event_ids_set, scenes_meta, prev_characters_on_scene,
        )
        canonical_names: list[str] = []
        for s in scenes_meta:
            if s.get("event_id") in active_event_ids_set:
                canonical_names.extend(s.get("canonical_characters") or [])
        return {
            "world_state": self._world_state_debug(world_state),
            "canonical_characters": sorted(set(canonical_names)),
            "chars_to_show": [c.get("character_id", "") for c in chars_to_show],
        }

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

        room_docs = (
            self.db.collection("multiInstances")
            .where("player_uids", "array_contains", uid)
            .get()
        )
        room_list = []
        empty_room_ids: list[str] = []
        for d in room_docs:
            data = d.to_dict()
            if not data.get("player_uids"):
                empty_room_ids.append(d.id)
                continue
            room_list.append(data)
        if empty_room_ids:
            # 참가자 없는 고아 방 정리는 응답을 지연시키지 않도록 백그라운드로 처리
            import threading
            for rid in empty_room_ids:
                threading.Thread(target=self._delete_multi_instance, args=(rid,), daemon=True).start()

        if not session_list and not room_list:
            return []

        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        lang = user_data.get("game_language") or "ko"

        content_ids = [d["content_id"] for d in session_list] + [r["content_id"] for r in room_list]
        unique_cids = set(content_ids)
        pub_refs = [self._content_pub_ref(cid) for cid in unique_cids]
        pub_docs = {d.id: d.to_dict() for d in self.db.get_all(pub_refs) if d.exists} if pub_refs else {}
        review_refs = [
            self.db.collection("ratings").document(cid).collection("reviews").document(uid)
            for cid in unique_cids
        ]
        rated_cids: set[str] = set()
        if review_refs:
            try:
                rated_cids = {
                    snap.reference.parent.parent.id
                    for snap in self.db.get_all(review_refs)
                    if snap.exists
                }
            except Exception:
                pass

        result = [
            {
                "slot": d.get("slot"),
                "session_id": d.get("session_id"),
                "instance_id": None,
                "status": None,
                "content_id": d["content_id"],
                "content_title": _localized_title(pub_docs.get(d["content_id"], {}), lang),
                "turn_count": d.get("layer2_state", {}).get("turn_count", 0),
                "is_my_content": d.get("is_my_content", False),
                "has_rated": d["content_id"] in rated_cids,
                "updated_at": d.get("updated_at"),
            }
            for d in session_list
        ]
        for r in room_list:
            party_id = (r.get("room_players", {}).get(uid) or {}).get("party_id")
            party = (r.get("parties", {}).get(party_id) or {}) if party_id else {}
            result.append({
                "slot": None,
                "session_id": None,
                "instance_id": r.get("instance_id"),
                "party_id": party_id,
                "status": r.get("status"),
                "content_id": r["content_id"],
                "content_title": _localized_title(pub_docs.get(r["content_id"], {}), lang),
                "turn_count": party.get("turn_count", 0),
                "is_my_content": False,
                "has_rated": r["content_id"] in rated_cids,
                "updated_at": r.get("updated_at"),
            })

        result.sort(key=lambda x: x.get("updated_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return result

    def delete_session(self, uid: str, session_id: str) -> None:
        ref = self._session_ref(session_id)
        doc = ref.get()
        if not doc.exists:
            raise AppError("SESSION_NOT_FOUND")
        data = doc.to_dict() or {}
        if uid not in data.get("players", []) and data.get("host_uid") != uid:
            raise AppPermissionError("NOT_YOUR_SESSION")
        ref.delete()

    # ── 게임 시작 ────────────────────────────────────────────
    async def start_game(self, uid: str, req: GameStartRequest) -> dict:
        assert_not_banned(self.db, uid)
        content_id = req.content_id
        pub_data, priv_data = load_content(self.db, content_id)

        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        slot_limit = _get_save_slot_limit(user_data)
        game_language = user_data.get("game_language") or "ko"
        # 슬롯 한도 확인만 필요하므로 전체 세션 목록(콘텐츠 조인·별점 조회 포함) 대신
        # slot_limit개까지만 가져오는 경량 카운트 쿼리를 사용한다.
        existing_count = len(
            self.db.collection("gameSessions")
            .where("players", "array_contains", uid)
            .limit(slot_limit)
            .get()
        )
        if existing_count >= slot_limit:
            raise AppError("SESSION_SLOTS_FULL", limit=slot_limit)

        session_id = str(uuid.uuid4())
        now = _now()

        characters = priv_data.get("characters", [])
        events = priv_data.get("events", [])
        char_states = self.story_manager.init_char_states(
            characters, priv_data.get("initial_relations", [])
        )
        protagonist = next((c for c in characters if c.get("is_protagonist")), None)
        protagonist_name = (protagonist.get("static") or {}).get("name", "") if protagonist else ""
        protagonist_id = protagonist.get("character_id", "") if protagonist else ""
        intro_event = self.story_manager.find_intro_event(events, [protagonist_id])
        intro_world = intro_event.get("world_state") if intro_event else None
        world_state = self.story_manager.init_world_state(events, initial_world=intro_world)
        self.story_manager.activate_intro_event(
            events, world_state, char_states,
            intro_event_id=intro_event.get("event_id") if intro_event else None,
            active_char_ids=[protagonist_id] if protagonist_id else None,
        )

        player_nickname = user_data.get("nickname", "")
        selected_character = protagonist_name if player_nickname and protagonist_name else None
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
            "selected_character": selected_character,
            "is_my_content": req.is_my_content,
            "scene_status": SceneStatus.PROCESSING.value,
            "current_scene": {},
            "layer2_state": {
                "choices_history": [],
                "turn_count": 0,
                "session_started_at": now,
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

        first_scene, _, raw_dialogue, _, _, _, state_changes = await self._generate_scene(
            session_id=session_id,
            content_id=content_id,
            pub_data=pub_data,
            priv_data=priv_data,
            layer2_state=session_doc["layer2_state"],
            choice_text=None,
            game_language=game_language,
            player_nickname=player_nickname,
            uid=uid,
        )

        # 최초 세션: 도입 사건 기준 전체 캐릭터 목표 초기 생성
        layer2_init = session_doc["layer2_state"]
        if intro_event:
            await self._update_char_goals(
                char_states=layer2_init.get("char_states", {}),
                characters=priv_data.get("characters", []),
                event_name=intro_event.get("name", ""),
                curr_stage=1,
            )

        # 첫 씬 state_changes 적용
        self.story_manager.apply_state_changes(
            layer2_init, state_changes,
            events=priv_data.get("events", []),
            characters=priv_data.get("characters", []),
            estimated_change=10,
            estimated_risk=10,
            actor_id=uid,
            characters_on_scene=first_scene.get("characters_on_scene"),
        )
        first_scene.pop("npc_actions", None)

        first_scene["tts_configs"] = self._compute_tts_configs(
            priv_data, layer2_init, first_scene, raw_dialogue,
            player_nickname=player_nickname, game_language=game_language,
        )
        audio_settings = priv_data.get("audio_settings", {})
        first_scene["bgm_hint"] = self._compute_bgm_hint(
            audio_settings, layer2_init, first_scene, priv_data.get("characters", []),
        )
        first_scene["sfx_hints"] = self._compute_sfx_hints([], None, audio_settings)
        first_scene["coin_balance"] = self._get_coin_balance(uid)
        first_scene["coin_costs"] = coin_costs(layer2_init.get("free_play", False))

        # 초기화 후 변경된 char_states/world_state + thumbnail을 한 번에 기록
        session_update: dict = {
            "layer2_state.char_states": layer2_init.get("char_states", {}),
            "layer2_state.world_state": layer2_init.get("world_state", {}),
            "layer2_state.history_reference_need": layer2_init.get("history_reference_need", 0.0),
            "layer2_state.known_char_ids": layer2_init.get("known_char_ids", []),
        }
        thumbnail_url = pub_data.get("thumbnail_url")
        if thumbnail_url:
            session_update["current_scene.background_image_url"] = thumbnail_url
            session_update["display_scene.background_image_url"] = thumbnail_url
            first_scene["background_image_url"] = thumbnail_url
        self._session_ref(session_id).update(session_update)

        self._update_play_stats(uid, content_id, is_new_session=True)

        layer2_after = session_doc["layer2_state"]
        return {
            "session_id": session_id,
            "slot": req.slot,
            "is_new": True,
            "first_scene": first_scene,
            "char_states": layer2_after.get("char_states", {}),
            "debug": {
                "world_state": self._world_state_debug(layer2_after.get("world_state", {})),
                "canonical_characters": first_scene.pop("_debug_canonical_characters", []),
                "chars_to_show": first_scene.pop("_debug_chars_to_show", []),
            },
        }

    def set_player_name(
        self, uid: str, session_id: str, name_choice: str, custom_name: Optional[str] = None,
    ) -> dict:
        """싱글플레이 게임 시작 직후, 플레이어를 스토리에서 어떻게 부를지 선택 반영.
        AI 재호출 없이 이미 생성된 씬(current_scene)의 character_id를 새 이름으로
        다시 치환해 display_scene/tts_configs만 갱신한다 (닉네임/캐릭터 이름/직접 입력)."""
        session_ref = self._session_ref(session_id)
        session_doc = session_ref.get()
        if not session_doc.exists:
            raise AppError("SESSION_NOT_FOUND")
        session_data = session_doc.to_dict()
        if session_data.get("uid") != uid:
            raise AppPermissionError("NOT_YOUR_SESSION")
        if session_data.get("session_type") != SessionType.SINGLE.value:
            raise AppError("NAME_SELECTION_SINGLE_ONLY")
        if session_data.get("scene_status") != SceneStatus.READY.value:
            raise AppError("FIRST_SCENE_NOT_READY")

        content_id = session_data["content_id"]
        pub_data, priv_data = load_content(self.db, content_id)
        characters = priv_data.get("characters", [])
        protagonist = next((c for c in characters if c.get("is_protagonist")), None)
        protagonist_id = protagonist.get("character_id", "") if protagonist else ""

        if name_choice == "nickname":
            user_data = self.db.collection("users").document(uid).get().to_dict() or {}
            player_nickname = user_data.get("nickname", "")
        elif name_choice == "character":
            player_nickname = ""  # 표시 로직이 캐릭터 자신의 이름/호칭으로 대체
        elif name_choice == "custom":
            custom_name = (custom_name or "").strip()
            if not custom_name:
                raise AppError("NAME_REQUIRED")
            self.credit.apply_gem(
                uid=uid, amount=-1, rate=0, tx_type=TransactionType.CUSTOM_NAME,
            )
            player_nickname = custom_name
        else:
            raise AppError("INVALID_NAME_CHOICE", name_choice=name_choice)

        game_language = session_data.get("game_language") or "ko"
        layer2 = session_data.get("layer2_state", {})
        char_states = layer2.get("char_states", {})
        current_scene = session_data.get("current_scene") or {}
        raw_dialogue = current_scene.get("dialogue") or []

        try:
            display_scene = self._build_display_scene_sp(
                current_scene, raw_dialogue, characters, char_states,
                protagonist_id, player_nickname, game_language,
            )
            existing_display = session_data.get("display_scene") or {}
            for key in ("tts_configs", "bgm_hint", "sfx_hints", "coin_balance", "background_image_url"):
                if key in existing_display:
                    display_scene[key] = existing_display[key]
            display_scene["tts_configs"] = self._compute_tts_configs(
                priv_data, layer2, current_scene, raw_dialogue,
                player_nickname=player_nickname, game_language=game_language,
            )
        except Exception:
            if name_choice == "custom":
                from app.shared.credit_guard import refund_credit
                refund_credit(self.credit, uid, 1, "gem", TransactionType.CUSTOM_NAME_REFUND)
            raise

        session_ref.update({
            "player_nickname": player_nickname,
            "display_scene": display_scene,
            "updated_at": _now(),
        })
        return {"first_scene": display_scene}

    # ── 멀티: 참여 ────────────────────────────────────────────
    def join_game(self, uid: str, req: JoinSessionRequest) -> dict:
        from google.cloud.firestore import ArrayUnion
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict()
        if not session_data:
            raise AppError("SESSION_NOT_FOUND")
        if session_data.get("session_type") != SessionType.MULTI.value:
            raise AppError("CANNOT_JOIN_SINGLE_SESSION")
        if session_data.get("lobby_status") != "lobby":
            raise AppError("SESSION_ALREADY_STARTED")
        if uid in session_data.get("players", []):
            raise AppError("ALREADY_JOINED_SESSION")
        max_players = session_data.get("max_players", 1)
        if len(session_data.get("players", [])) >= max_players:
            raise AppError("SESSION_FULL", max_players=max_players)

        session_ref.update({
            "players": ArrayUnion([uid]),
            f"layer2_state.party_states.{uid}": {
                "consecutive": {"last_type": None, "count": 0, "risk_modifier": 1.0, "change_modifier": 1.0},
            },
            "updated_at": _now(),
        })

        pub_data = self._content_pub_ref(session_data["content_id"]).get().to_dict() or {}
        players_after = session_data.get("players", []) + [uid]
        _lang = (self.db.collection("users").document(uid).get().to_dict() or {}).get("game_language") or "ko"
        logger.info(f"Player joined multi session: uid={uid}, session={req.session_id}")
        return {
            "session_id": req.session_id,
            "lobby_status": "lobby",
            "host_uid": session_data.get("host_uid"),
            "players": players_after,
            "max_players": max_players,
            "content_id": session_data["content_id"],
            "content_title": _localized_title(pub_data, _lang),
            "conflict_resolution": session_data.get("conflict_resolution", "host"),
        }

    # ── 멀티: 게임 시작 (호스트) ───────────────────────────────
    async def ready_game(self, uid: str, req: MultiReadyRequest) -> dict:
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict()
        if not session_data:
            raise AppError("SESSION_NOT_FOUND")
        if session_data.get("host_uid") != uid:
            raise AppPermissionError("HOST_ONLY_CAN_START")
        if session_data.get("session_type") != SessionType.MULTI.value:
            raise AppError("NOT_MULTI_SESSION")
        if session_data.get("lobby_status") != "lobby":
            raise AppError("SESSION_ALREADY_STARTED")
        players = session_data.get("players", [])
        if len(players) < 2:
            raise AppError("MIN_PLAYERS_REQUIRED", min_players=2)

        content_id = session_data["content_id"]
        pub_data, priv_data = load_content(self.db, content_id)

        session_ref.update({
            "lobby_status": "playing",
            "scene_status": SceneStatus.PROCESSING.value,
            "updated_at": _now(),
        })

        layer2_state = session_data.get("layer2_state", {})
        first_scene, _, raw_dialogue, _, _, _, state_changes = await self._generate_scene(
            session_id=req.session_id,
            content_id=content_id,
            pub_data=pub_data,
            priv_data=priv_data,
            layer2_state=layer2_state,
            choice_text=None,
            game_language=session_data.get("game_language") or "ko",
            uid=uid,
        )

        # 도입 사건 기준 전체 캐릭터 목표 초기 생성
        active_ids = (layer2_state.get("world_state") or {}).get("active_event_ids", [])
        all_events = priv_data.get("events", [])
        intro_ev = next((e for e in all_events if e.get("event_id") in active_ids), all_events[0] if all_events else None)
        if intro_ev:
            await self._update_char_goals(
                char_states=layer2_state.get("char_states", {}),
                characters=priv_data.get("characters", []),
                event_name=intro_ev.get("name", ""),
                curr_stage=1,
            )

        # 첫 씬 state_changes 적용
        self.story_manager.apply_state_changes(
            layer2_state, state_changes,
            events=priv_data.get("events", []),
            characters=priv_data.get("characters", []),
            estimated_change=10,
            estimated_risk=10,
            actor_id=uid,
            characters_on_scene=first_scene.get("characters_on_scene"),
        )
        first_scene.pop("npc_actions", None)

        self._update_play_stats(uid, content_id, is_new_session=True)

        first_scene["tts_configs"] = self._compute_tts_configs(
            priv_data, layer2_state, first_scene, raw_dialogue,
            player_nickname=session_data.get("player_nickname", ""),
            game_language=session_data.get("game_language") or "ko",
        )
        audio_settings = priv_data.get("audio_settings", {})
        first_scene["bgm_hint"] = self._compute_bgm_hint(
            audio_settings, layer2_state, first_scene, priv_data.get("characters", []),
        )
        first_scene["sfx_hints"] = self._compute_sfx_hints([], None, audio_settings)
        first_scene["coin_balance"] = self._get_coin_balance(uid)
        first_scene["coin_costs"] = coin_costs(layer2_state.get("free_play", False))

        thumbnail_url = pub_data.get("thumbnail_url")
        if thumbnail_url:
            first_scene["background_image_url"] = thumbnail_url

        # 변경된 char_states/world_state 저장
        session_ref.update({
            "layer2_state.char_states": layer2_state.get("char_states", {}),
            "layer2_state.world_state": layer2_state.get("world_state", {}),
            "layer2_state.history_reference_need": layer2_state.get("history_reference_need", 0.0),
            "layer2_state.known_char_ids": layer2_state.get("known_char_ids", []),
        })

        logger.info(f"Multi game started: session={req.session_id}, players={players}")
        return {
            "session_id": req.session_id,
            "lobby_status": "playing",
            "players": players,
            "first_scene": first_scene,
            "char_states": layer2_state.get("char_states", {}),
            "debug": {
                "world_state": self._world_state_debug(layer2_state.get("world_state", {})),
                "canonical_characters": first_scene.pop("_debug_canonical_characters", []),
                "chars_to_show": first_scene.pop("_debug_chars_to_show", []),
            },
        }

    # ── 공통 전처리 (next_scene / next_scene_split_stream 공유) ─────

    async def _prepare_next_scene(
        self, uid: str, req: GameNextRequest, timer: Optional[PhaseTimer] = None,
    ) -> dict:
        """next_scene / next_scene_split_stream 공통 전처리.
        반환: 컨텍스트 dict. 'early_return' 키가 있으면 즉시 반환용 응답.

        timer를 넘기면 이 함수 안의 Firestore 왕복을 구간별로 나눠 기록한다.
        전체를 prepare 한 덩어리로 재면 1.3초가 어디서 나오는지 알 수 없어,
        병렬화 대상을 고르기 전에 근거를 남기기 위한 것이다. 조기 반환 경로는
        타이밍 로그를 남기지 않으므로 마크가 중간에 끊겨도 무방하다."""
        # 제재 확인용 users 문서와 세션 문서는 서로 독립인데 순차로 읽고 있었다.
        # 게다가 users 문서는 뒤의 한도 검사(등급 조회)가 한 번 더 읽었다 —
        # 같은 턴에 같은 문서를 두 번 읽은 셈이다. 한 번만 읽어 둘 다에 쓴다.
        session_ref = self._session_ref(req.session_id)
        user_data, session_data = await asyncio.gather(
            asyncio.to_thread(
                lambda: self.db.collection("users").document(uid).get().to_dict() or {}
            ),
            asyncio.to_thread(lambda: session_ref.get().to_dict()),
        )
        assert_not_banned_data(user_data)
        if timer:
            timer.mark("ban_session")
        if not session_data:
            raise AppError("SESSION_NOT_FOUND")
        if uid not in session_data.get("players", []) and session_data.get("host_uid") != uid:
            raise AppPermissionError("NOT_YOUR_SESSION")
        if session_data.get("lobby_status", "playing") == "lobby":
            raise AppError("GAME_NOT_STARTED_HOST_MUST_READY")
        content_id = session_data["content_id"]

        # choice_id, custom_text 모두 없으면 AI 호출 없이 현재 장면 재반환
        if req.choice_id is None and not req.custom_text:
            layer2 = session_data.get("layer2_state", {})
            current_scene = session_data.get("current_scene") or {}
            display_scene = session_data.get("display_scene") or current_scene
            _, priv_data = load_content(self.db, content_id)
            return {"early_return": {
                **display_scene,
                "background_image_url": current_scene.get("background_image_url"),
                "coin_balance": self._get_coin_balance(uid),
                "coin_costs": coin_costs(layer2.get("free_play", False)),
                # 이어하기에서도 잔여 횟수를 실어 준다 — 코인 잔액과 같은 이유로,
                # 클라이언트가 첫 행동을 시도하기 전에 한도를 알아야 한다.
                # 등급은 위에서 읽은 users 문서를 재사용하므로 읽기는 1회 늘어난다.
                "daily_remaining": self.monitor.remaining_quota(
                    uid, RequestType.GAME_NEXT, user_data,
                ),
                "should_show_rating": False,
                "turn_count": layer2.get("turn_count", 0),
                "char_states": layer2.get("char_states", {}),
                "bgm_hint": current_scene.get("bgm_hint"),
                "sfx_hints": current_scene.get("sfx_hints", []),
                "tts_configs": self._compute_tts_configs(
                    priv_data, layer2, current_scene, current_scene.get("dialogue", []),
                    player_nickname=session_data.get("player_nickname", ""),
                    game_language=session_data.get("game_language") or "ko",
                ),
                "debug": self._build_reload_debug(layer2, priv_data, current_scene),
            }}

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
            return {"early_return": {
                "status": "waiting",
                "message": "다른 플레이어의 제출을 기다리는 중입니다.",
                "coin_balance": self._get_coin_balance(uid),
                "coin_costs": coin_costs(
                    (session_data.get("layer2_state") or {}).get("free_play", False)
                ),
            }}

        pub_data, priv_data = load_content(self.db, content_id)
        if timer:
            timer.mark("content")
        layer2 = session_data.get("layer2_state", {})

        # 세션 전용 동적 사건을 콘텐츠 사건과 병합(콘텐츠 문서는 불변, 세션 메모리에만 존재).
        _session_events = layer2.get("session_events", [])
        if _session_events:
            priv_data = {**priv_data, "events": list(priv_data.get("events", [])) + _session_events}

        choice_text = None
        selected_choice_type = None
        is_custom = False

        selected_estimated_change: int = 10
        selected_estimated_risk: int = 10
        if _resolved.choice_id is not None:
            current = session_data.get("current_scene", {})
            for c in current.get("choices", []):
                if c.get("id") == _resolved.choice_id:
                    choice_text = c.get("text", "")
                    selected_choice_type = c.get("choice_type")
                    selected_estimated_change = c.get("estimated_change") or (
                        0 if c.get("choice_type") == "move" else 10
                    )
                    selected_estimated_risk = c.get("estimated_risk") or (
                        0 if c.get("choice_type") == "move" else 10
                    )
                    break

        elif _resolved.custom_text is not None:
            is_custom = True
            choice_text = _resolved.custom_text
            selected_choice_type = "custom"

        # 커스텀 텍스트 입력 모더레이션 — 응답 지연을 만들지 않도록 판정을 백그라운드로
        # 시작해 과금·세션 갱신·한도 확인과 병렬 진행하고, AI 장면 생성 직전에 결과를
        # 확인한다. 차단 시 코인 환불 + 안전 위반 제재 누적(입력 기준). 판정 실패는 통과.
        # NSFW 허용 콘텐츠(is_adult)는 모더레이션을 건너뛰고 장면 생성 AI 자체의
        # 안전 설정에 맡긴다(이미지/비디오 생성과 동일한 정책).
        mod_task = None
        if is_custom and not pub_data.get("is_adult", False):
            from app.shared.moderation_service import check_text
            mod_task = asyncio.create_task(check_text(
                self.db, uid, "custom_text", choice_text,
                is_adult=False, content_id=content_id,
            ))

        req_type = RequestType.GAME_NEXT

        def _charge() -> tuple[Optional[dict], int]:
            if not (is_custom or _resolved.choice_id is not None):
                return None, 0
            if is_custom:
                coin_amount = CUSTOM_TEXT_COIN_COST
            elif layer2.get("free_play", False):
                coin_amount = FREE_PLAY_COIN_COST
            else:
                coin_amount = TEXT_COIN_COST
            tx_type = TransactionType.CUSTOM_TEXT if is_custom else TransactionType.TEXT
            tx = self.credit.apply_coin(
                uid=uid, amount=-coin_amount, tx_type=tx_type, content_id=content_id,
            )
            return tx, coin_amount

        def _mark_processing() -> None:
            session_ref.update({
                "scene_status": SceneStatus.PROCESSING.value,
                "updated_at": _now(),
            })

        # 차감은 AI 호출보다 항상 짧게 끝나므로 결과를 기다리지 않고 띄워만 두고,
        # AI 생성이 끝난 뒤 씬을 저장하기 직전에 확정한다(_generate_scene). 그러면
        # 차감 왕복이 AI 시간에 가려 응답 경로에서 사라진다.
        # processing 표시·한도 확인은 AI 호출을 가로막는 판정이라 여기서 끝낸다.
        coin_task = asyncio.create_task(asyncio.to_thread(_charge))

        async def _settle_charge() -> tuple[Optional[dict], int]:
            """차감 결과 확정. 실패는 그대로 전파한다(과금 대상이 없으면 (None, 0))."""
            return await coin_task

        async def _rollback_charge() -> None:
            """턴이 성립하지 않을 때 이미 끝난 차감을 되돌린다."""
            try:
                tx, spent = await coin_task
            except Exception:
                return  # 차감 자체가 실패 — 되돌릴 것이 없다
            if not tx or spent <= 0:
                return
            try:
                self.credit.apply_coin(
                    uid=uid, amount=spent,
                    tx_type=TransactionType.CUSTOM_TEXT_REFUND if is_custom
                    else TransactionType.TEXT_REFUND,
                    content_id=content_id,
                )
            except Exception:
                logger.error(f"Coin rollback failed on turn abort (uid={uid})", exc_info=True)

        proc_res, limit_res = await asyncio.gather(
            asyncio.to_thread(_mark_processing),
            asyncio.to_thread(self.monitor.check_limit, uid, req_type, user_data),
            return_exceptions=True,
        )
        # 한도 초과 등으로 턴을 시작할 수 없으면 차감을 되돌린 뒤 전파한다.
        for _res in (proc_res, limit_res):
            if isinstance(_res, BaseException):
                await _rollback_charge()
                raise _res
        # 이번 턴을 쓰고 남는 일일 횟수. 응답에 실어 보내 다음 턴을 고르기 전에
        # 알 수 있게 한다(지금은 제출한 뒤에야 에러로 알게 된다).
        daily_remaining = limit_res
        if timer:
            timer.mark("limit")

        is_free_play = layer2.get("free_play", False)

        # 자유플레이 중 사건이 고갈(active·possible 모두 없음)되면 세션 전용 사건 1개를
        # 동적 생성해 이야기를 이어간다. 콘텐츠 문서는 건드리지 않고 세션에만 추가.
        sess_ev_cost = 0.0
        if is_free_play and session_data.get("max_players", 1) == 1:
            sess_ev_cost = await self._maybe_generate_session_event(layer2, priv_data, session_data)
        # 조건부로 도는 두 구간은 실행되지 않아도 마크한다 — 0ms가 곧 "안 돌았다"는
        # 근거이고, 구간 합이 totalMs와 어긋나지 않는다.
        if timer:
            timer.mark("session_event")

        # 병렬 시작해 둔 커스텀 텍스트 판정 결과 확인 — 장면 생성 AI 호출 직전 지점
        if mod_task is not None:
            mod = await mod_task
            if not mod.allowed:
                # 입력이 차단되면 AI를 호출하지 않으므로 여기서 차감을 확정·취소한다.
                await _rollback_charge()
                session_ref.update({
                    "scene_status": SceneStatus.READY.value,
                    "updated_at": _now(),
                })
                viol = record_safety_ban(self.db, uid)
                current_scene = session_data.get("current_scene") or {}
                display_scene = session_data.get("display_scene") or current_scene
                return {"early_return": {
                    **display_scene,
                    "background_image_url": current_scene.get("background_image_url"),
                    "coin_balance": self._get_coin_balance(uid),
                    "coin_costs": coin_costs(layer2.get("free_play", False)),
                    "coin_spent": 0,
                    "warning_message": viol.get("warning") or _SAFETY_WARNING,
                    "categories": [{"key": d.key, "confidence": d.confidence} for d in mod.category_details],
                    "turn_count": layer2.get("turn_count", 0),
                    "char_states": layer2.get("char_states", {}),
                }}
        if timer:
            timer.mark("moderation")

        return {
            "session_ref": session_ref,
            "session_data": session_data,
            "content_id": content_id,
            "pub_data": pub_data,
            "priv_data": priv_data,
            "layer2": layer2,
            "choice_text": choice_text,
            "selected_choice_type": selected_choice_type,
            # 차감은 아직 진행 중일 수 있다. AI 생성 후 settle_charge로 확정한다.
            "coin_task": coin_task,
            "settle_charge": _settle_charge,
            "coin_tx": None,
            "coin_spent": 0,
            "is_custom": is_custom,
            "selected_estimated_change": selected_estimated_change,
            "selected_estimated_risk": selected_estimated_risk,
            "is_free_play": is_free_play,
            "_resolved": _resolved,
            "req_type": req_type,
            "sess_ev_cost": sess_ev_cost,
            "daily_remaining": daily_remaining,
        }

    # ── 공통 후처리 (next_scene / next_scene_split_stream 공유) ─────

    async def _post_process_scene(
        self,
        uid: str,
        req: GameNextRequest,
        ctx: dict,
        scene: dict,
        raw_dialogue,
        referenced_scene_id: Optional[str],
        referenced_scene_position: Optional[float],
        ai_cost_krw: float,
        state_changes: dict,
    ) -> dict:
        """next_scene / next_scene_split_stream 공통 후처리.
        state_changes 적용, history 갱신, Firestore 저장, 정산 등. 최종 result dict 반환."""
        session_ref = ctx["session_ref"]
        session_data = ctx["session_data"]
        content_id = ctx["content_id"]
        pub_data = ctx["pub_data"]
        priv_data = ctx["priv_data"]
        layer2 = ctx["layer2"]
        coin_tx = ctx["coin_tx"]
        coin_spent = ctx["coin_spent"]
        is_custom = ctx["is_custom"]
        is_free_play = ctx["is_free_play"]
        _resolved = ctx["_resolved"]
        req_type = ctx["req_type"]
        selected_estimated_change = ctx["selected_estimated_change"]
        selected_estimated_risk = ctx["selected_estimated_risk"]
        choice_text = ctx["choice_text"]

        try:
            ai_cost_krw += ctx["sess_ev_cost"]

            # 환불 후 잔액을 보관해 응답에 싣는다. coin_tx["balance_after"]는 차감 직후
            # 값이라, 여기서 환불하고도 그대로 내려보내면 클라이언트가 잔액을 실제보다
            # 낮게 표시한다.
            refunded_balance = None
            if scene.get("warning_message") and coin_spent > 0:
                refund_type = TransactionType.CUSTOM_TEXT_REFUND if is_custom else TransactionType.TEXT_REFUND
                refund_tx = self.credit.apply_coin(
                    uid=uid, amount=coin_spent, tx_type=refund_type, content_id=content_id,
                )
                refunded_balance = refund_tx["balance_after"]
                coin_spent = 0

            stage_advances = self.story_manager.apply_state_changes(
                layer2, state_changes,
                events=priv_data.get("events", []),
                characters=priv_data.get("characters", []),
                estimated_change=selected_estimated_change,
                estimated_risk=0 if is_free_play else selected_estimated_risk,
                actor_id=uid,
                characters_on_scene=scene.get("characters_on_scene"),
            )

            if stage_advances or not layer2.get("world_state", {}).get("active_event_ids"):
                await self._process_stage_advances(
                    layer2=layer2,
                    scene=scene,
                    priv_data=priv_data,
                    stage_advances=stage_advances,
                    events_info={e.get("event_id", ""): e for e in priv_data.get("events", [])},
                    history_so_far=layer2.get("choices_history", []),
                )
            timer = ctx.get("timer")
            if timer:
                timer.mark("stage")

            # 자유 플레이 → 일반 모드 복귀: primary event 감지
            resumed_from_free_play = False
            if is_free_play:
                ws = layer2.get("world_state", {})
                if ws.get("active_event_ids"):
                    layer2["free_play"] = False
                    is_free_play = False
                    resumed_from_free_play = True

            # 게임 클리어 감지
            is_game_clear = False
            ending_story = ""
            if not is_free_play and not resumed_from_free_play:
                ws = layer2.get("world_state", {})
                is_game_clear = (
                    not ws.get("active_event_ids")
                    and not ws.get("possible_event_ids")
                    and bool(ws.get("finished_event_ids"))
                )
                if is_game_clear:
                    ending_story = await self._generate_ending_story(layer2, priv_data, pub_data)
                    layer2["game_clear"] = True
                    layer2["free_play"] = True
                    layer2["ending_story"] = ending_story

            effective_type = "custom" if _resolved.custom_text else ctx["selected_choice_type"]
            self.story_manager.update_consecutive(layer2, uid, effective_type)

            turn = layer2.get("turn_count", 0) + 1
            history = layer2.get("choices_history", [])
            mapped_user_action = choice_text or ""
            protagonist_id = next(
                (c.get("character_id", "") for c in priv_data.get("characters", []) if c.get("is_protagonist")),
                "",
            )
            player_label = session_data.get("player_nickname", "") or "주인공"
            if protagonist_id and player_label:
                pat = re.compile(r"(?<!\w)" + re.escape(player_label) + r"(?![A-Za-z0-9_])")
                mapped_user_action = pat.sub(protagonist_id, mapped_user_action)
            mapped_user_action = self.context_builder._map_names_to_ids(
                mapped_user_action, priv_data.get("characters", []),
                exclude_ids={protagonist_id} if protagonist_id else None,
            )
            prev_scene = session_data.get("current_scene") or {}
            history.append({
                "turn": turn,
                "outcome_description": prev_scene.get("outcome_description") or "",
                "dialogue": prev_scene.get("dialogue") or [],
                "user_action": mapped_user_action,
                "npc_actions": prev_scene.get("npc_actions") or [],
            })

            history = history[-20:]

            audio_settings = priv_data.get("audio_settings", {})
            bgm_hint = self._compute_bgm_hint(audio_settings, layer2, scene, priv_data.get("characters", []))
            sfx_hints = self._compute_sfx_hints(stage_advances, _resolved.custom_text, audio_settings)
            tts_configs = self._compute_tts_configs(
                priv_data, layer2, scene, raw_dialogue,
                player_nickname=session_data.get("player_nickname", ""),
                game_language=session_data.get("game_language") or "ko",
            )

            should_show_rating = self._should_show_rating(req.session_id, uid, content_id, turn, pub_data, layer2)

            firestore_update = {
                "layer2_state.turn_count": turn,
                "layer2_state.choices_history": history,
                "layer2_state.history_reference_need": layer2.get("history_reference_need", 0.0),
                "layer2_state.char_states": layer2.get("char_states", {}),
                "layer2_state.world_state": layer2.get("world_state", {}),
                "layer2_state.known_char_ids": layer2.get("known_char_ids", []),
                "layer2_state.session_events": layer2.get("session_events", []),
                f"layer2_state.party_states.{uid}.consecutive": (
                    layer2.get("party_states", {}).get(uid, {}).get("consecutive", {})
                ),
                "current_scene.bgm_hint": bgm_hint,
                "current_scene.sfx_hints": sfx_hints,
                "current_scene.should_show_rating": should_show_rating,
                "display_scene.bgm_hint": bgm_hint,
                "display_scene.sfx_hints": sfx_hints,
                "display_scene.should_show_rating": should_show_rating,
                "scene_status": SceneStatus.READY.value,
                "updated_at": _now(),
            }
            if is_game_clear:
                firestore_update["layer2_state.game_clear"] = True
                firestore_update["layer2_state.free_play"] = True
                firestore_update["layer2_state.ending_story"] = ending_story
            if resumed_from_free_play:
                firestore_update["layer2_state.free_play"] = False
            session_ref.update(firestore_update)

            # 플레이 통계·사용량·정산은 클라이언트 응답에 쓰이지 않는 북키핑이다.
            # 응답 경로에서 빼 Firestore 왕복(정산은 트랜잭션)만큼의 지연을 없앤다.
            # 한도 검사는 이미 턴 시작 시 check_limit으로 끝났고, record_usage와의
            # 간격은 원래도 AI 생성 시간만큼 벌어져 있었으므로 판정에 영향이 없다.
            _settlement_gems = coin_spent / GEM_TO_COIN_RATE if coin_spent > 0 else 0.0

            def _bookkeeping() -> None:
                try:
                    self._update_play_stats(uid, content_id, is_new_session=False)
                    self.credit.record_play_turn(
                        uid,
                        mode="multi" if session_data.get("max_players", 1) > 1 else "single",
                    )
                    self.monitor.record_usage(uid, req_type, actual_cost_krw=ai_cost_krw)
                    self.monitor.log_request(
                        uid, req_type, success=True, content_id=content_id, actual_cost_krw=ai_cost_krw,
                    )
                except Exception:
                    logger.error(f"Turn bookkeeping failed (uid={uid})", exc_info=True)
                if _settlement_gems > 0:
                    try:
                        self.settlement.distribute_revenue(
                            content_id=content_id,
                            consumer_uid=uid,
                            gems_consumed=_settlement_gems,
                        )
                    except Exception:
                        pass

            _run_in_background(asyncio.to_thread(_bookkeeping))
            if timer:
                timer.mark("commit")

            if refunded_balance is not None:
                coin_balance = refunded_balance
            else:
                coin_balance = coin_tx["balance_after"] if coin_tx else self._get_coin_balance(uid)

            debug_world = self._world_state_debug(layer2.get("world_state", {}))
            result = {
                **scene,
                "coin_balance": coin_balance,
                "coin_costs": coin_costs(layer2.get("free_play", False)),
                # 이번 턴을 쓰고 남은 일일 횟수. 코인 잔액과 같은 방식으로
                # 클라이언트가 들고 있다가 다음 턴 선택지를 미리 제한한다.
                "daily_remaining": ctx.get("daily_remaining"),
                "should_show_rating": should_show_rating,
                "turn_count": turn,
                "char_states": layer2.get("char_states", {}),
                "bgm_hint": bgm_hint,
                "sfx_hints": sfx_hints,
                "tts_configs": tts_configs,
                "game_clear": is_game_clear,
                "free_play": layer2.get("free_play", False),
                "debug": {
                    "world_state": debug_world,
                    "state_changes": state_changes,
                    "stage_advances": [
                        {"event_id": eid, "prev_stage": ps, "curr_stage": cs}
                        for eid, ps, cs in stage_advances
                    ],
                    "referenced_scene_id": referenced_scene_id,
                    "referenced_scene_position": referenced_scene_position,
                    "canonical_characters": scene.pop("_debug_canonical_characters", []),
                    "chars_to_show": scene.pop("_debug_chars_to_show", []),
                },
            }
            if is_game_clear:
                result["ending_story"] = self._apply_character_labels(
                    ending_story, scene, priv_data.get("characters", []), layer2.get("char_states", {}),
                    session_data.get("player_nickname", ""), session_data.get("game_language") or "ko",
                )
            return result
        except Exception as bg_err:
            logger.error(f"Background post-processing failed: {bg_err}", exc_info=True)
            return {}

    # ── 다음 장면 (REST) ────────────────────────────────────────────

    async def next_scene(self, uid: str, req: GameNextRequest) -> dict:
        timer = PhaseTimer()
        ctx = await self._prepare_next_scene(uid, req, timer)
        if "early_return" in ctx:
            return ctx["early_return"]
        ctx["timer"] = timer

        session_ref = ctx["session_ref"]
        settle_charge = ctx["settle_charge"]
        req_type = ctx["req_type"]

        try:
            scene, _, raw_dialogue, referenced_scene_id, referenced_scene_position, ai_cost_krw, state_changes = await self._generate_scene(
                session_id=req.session_id,
                content_id=ctx["content_id"],
                pub_data=ctx["pub_data"],
                priv_data=ctx["priv_data"],
                layer2_state=ctx["layer2"],
                choice_text=ctx["choice_text"],
                game_language=ctx["session_data"].get("game_language") or "ko",
                player_nickname=ctx["session_data"].get("player_nickname", ""),
                is_multiplayer=ctx["session_data"].get("max_players", 1) > 1,
                prev_background_image_url=(ctx["session_data"].get("current_scene") or {}).get("background_image_url"),
                prev_characters_on_scene=(ctx["session_data"].get("current_scene") or {}).get("characters_on_scene"),
                uid=uid,
                free_play=ctx["is_free_play"],
                timer=timer,
                settle_charge=settle_charge,
            )

            # _generate_scene이 씬 저장 직전에 확정해 둔 결과(이미 완료된 태스크)
            ctx["coin_tx"], ctx["coin_spent"] = await settle_charge()

            result = await self._post_process_scene(
                uid, req, ctx, scene, raw_dialogue,
                referenced_scene_id, referenced_scene_position,
                ai_cost_krw, state_changes,
            )
            timing = timer.fields()
            logger.info(
                f"next_scene timing: {PhaseTimer.render(timing)}",
                extra={
                    "sessionId": req.session_id, "turnMode": "single",
                    **rag_fields(ctx["is_free_play"]), **timing,
                },
            )
            return result

        except Exception as e:
            self.monitor.log_request(uid, req_type, success=False, content_id=ctx["content_id"])
            # 차감 결과를 확정한 뒤 되돌린다. 차감 자체가 실패해 여기 온 경우엔
            # 되돌릴 것이 없으므로 settle_charge가 예외를 내고 건너뛴다.
            try:
                coin_tx, coin_spent = await settle_charge()
            except Exception:
                coin_tx, coin_spent = None, 0
            if coin_tx:
                try:
                    self.credit.apply_coin(
                        uid=uid, amount=coin_spent,
                        tx_type=TransactionType.CUSTOM_TEXT_REFUND
                        if ctx["is_custom"] else TransactionType.TEXT_REFUND,
                        content_id=ctx["content_id"],
                    )
                except Exception as refund_err:
                    logger.error(f"Coin rollback failed: {refund_err}")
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
            raise AppError("SESSION_NOT_FOUND")
        if uid not in session_data.get("players", []) and session_data.get("host_uid") != uid:
            raise AppPermissionError("NOT_YOUR_SESSION")
        content_id = session_data["content_id"]

        current_scene = session_data.get("current_scene", {})
        target_choice = next(
            (c for c in current_scene.get("choices", []) if c.get("id") == req.choice_id),
            None,
        )
        if not target_choice:
            raise AppError("CHOICE_NOT_FOUND")

        hint_coin_tx = self.credit.apply_coin(
            uid=uid,
            amount=-HINT_COIN_COST,
            tx_type=TransactionType.HINT,
            content_id=content_id,
        )

        pub_data, priv_data = load_content(self.db, content_id)
        layer2 = session_data.get("layer2_state", {})

        events_info = {e.get("event_id", ""): e for e in priv_data.get("events", [])}
        world_state = layer2.get("world_state", {})
        active_events = []
        for eid in world_state.get("active_event_ids", []):
            info = events_info.get(eid)
            if not info:
                continue
            active_events.append({
                "name": info.get("name", eid),
                "stage": (world_state.get("events", {}).get(eid) or {}).get("stage", 0),
                "first_occurrence_condition": info.get("first_occurrence_condition") or {},
                "second_occurrence_condition": info.get("second_occurrence_condition") or {},
            })

        try:
            system_prompt, user_msg = self.context_builder.build_hint_prompt(
                choice=target_choice,
                layer2_state=layer2,
                content_context=priv_data.get("context", ""),
                characters=priv_data.get("characters", []),
                active_events=active_events,
                game_language=session_data.get("game_language") or "ko",
            )
            hint_data, _ = await self.ai_service.generate_hint(system_prompt, user_msg, is_adult=pub_data.get("is_adult", False))
        except ContentSafetyError:
            self.credit.apply_coin(
                uid=uid, amount=HINT_COIN_COST,
                tx_type=TransactionType.HINT_REFUND,
                content_id=content_id,
            )
            return {
                "hint": "이 선택은 예상치 못한 결과로 이어질 수 있습니다.",
                "coin_balance": hint_coin_tx["balance_after"] + HINT_COIN_COST,
                "warning_message": _SAFETY_WARNING,
            }
        except Exception:
            self.credit.apply_coin(
                uid=uid, amount=HINT_COIN_COST,
                tx_type=TransactionType.HINT_REFUND,
                content_id=content_id,
            )
            raise

        return {
            "hint": hint_data.get("hint", ""),
            "coin_balance": hint_coin_tx["balance_after"],
        }

    def _merge_char_state(self, layer2, scene_data, char_a_id, char_b_id):
        _merge_char_link_state(layer2, scene_data, char_a_id, char_b_id)

    # ── 게임 종료 ────────────────────────────────────────────
    async def end_game(self, uid: str, req: EndGameRequest) -> dict:
        session_ref = self._session_ref(req.session_id)
        session_data = session_ref.get().to_dict() or {}
        if not session_data:
            raise AppError("SESSION_NOT_FOUND")
        if uid not in session_data.get("players", []) and session_data.get("host_uid") != uid:
            raise AppPermissionError("NOT_YOUR_SESSION")
        content_id = session_data["content_id"]

        pub_data, priv_data = load_content(self.db, content_id)
        layer2 = session_data.get("layer2_state", {})

        result = self.story_manager.calculate_match_rate(layer2, priv_data)
        session_ref.update({"status": "completed", "updated_at": _now()})

        turn_count = layer2.get("turn_count", 0)
        should_rate = False
        if turn_count >= 10:
            try:
                should_rate = _rating_eligible(self.db, content_id, uid, pub_data)
            except Exception:
                pass
        result["should_show_rating"] = should_rate

        return result

    # ── 게임 클리어 엔딩 생성 ──────────────────────────────────

    async def _generate_ending_story(self, layer2: dict, priv_data: dict, pub_data: dict) -> str:
        ws = layer2.get("world_state", {})
        events_state = ws.get("events", {})
        summaries = []
        for eid in ws.get("finished_event_ids", []):
            ev = events_state.get(eid, {})
            s = ev.get("stage_summary")
            if s:
                summaries.append(s)

        history = layer2.get("choices_history", [])[-15:]
        history_text = "\n".join(
            f"턴{h.get('turn', '?')}: {h.get('user_action', '')}" for h in history
        )

        title = pub_data.get("title", "")
        synopsis = priv_data.get("background", {}).get("synopsis", "")

        prompt = (
            f"다음 인터랙티브 스토리 '{title}'의 엔딩을 300-500자로 작성해주세요.\n\n"
            f"시놉시스: {synopsis[:300]}\n\n"
            f"완료된 이벤트 요약:\n{chr(10).join(summaries[:5])}\n\n"
            f"최근 플레이어 행동:\n{history_text}\n\n"
            "모든 사건이 마무리된 상태입니다. 플레이어의 선택에 따른 결말을 감동적으로 마무리해주세요."
        )

        try:
            text, _ = await self.ai_service.generate_summary(prompt, max_output_tokens=1024, max_chars=500)
            return text
        except Exception as e:
            logger.warning(f"Ending story generation failed: {e}")
            return "모든 이벤트가 완료되었습니다. 축하합니다!"

    # ── 내부 헬퍼 ────────────────────────────────────────────
    def _load_content(self, content_id: str) -> tuple[dict, dict]:
        pub = self._content_pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data.get("is_deleted"):
            raise AppError("CONTENT_HIDDEN")
        priv = self._content_priv_ref(content_id).get()
        if not priv.exists:
            raise AppError("CONTENT_DATA_NOT_FOUND")
        priv_data = priv.to_dict()
        from app.domains.content.services.content_service import _download_context_cached
        priv_data["context"] = _download_context_cached(priv_data.get("context_storage_url", ""))
        return pub_data, priv_data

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
        진행 중인 사건이 없으면(stage_advances가 비어있어도) 가능한 사건의 activate 여부만 확인한다.
        """
        import asyncio

        scene_char_ids = [
            c.get("character_id", "") for c in scene.get("characters_on_scene", [])
        ] or list(layer2.get("char_states", {}).keys())

        world_state = layer2.setdefault("world_state", {})
        events_state = world_state.setdefault("events", {})

        def _possible_events() -> list[dict]:
            logger.debug(
                "  [POSSIBLE] %s",
                [
                    f"{pid}(p{(events_info.get(pid) or {}).get('priority', 1)})"
                    for pid in world_state.get("possible_event_ids", [])
                ],
            )
            active_ids = set(world_state.get("active_event_ids", []))
            return [
                {
                    "event_id": pid,
                    "name": (events_info.get(pid) or {}).get("name", pid),
                    "description": (events_info.get(pid) or {}).get("description", ""),
                    "priority": (events_info.get(pid) or {}).get("priority", 1),
                }
                for pid in world_state.get("possible_event_ids", [])
                if pid not in active_ids
            ]

        def _activate(activate_event_ids: list[str], possible_events: list[dict]) -> list[str]:
            logger.debug("  [PRE_ACTIVATE] possible_events=%s", [e["event_id"] for e in possible_events])
            priority_of = {e["event_id"]: e.get("priority", 1) for e in possible_events}
            possible_ids = world_state.get("possible_event_ids", [])
            active_list = world_state.setdefault("active_event_ids", [])

            # 신규 active 판단: 유효하고 아직 active가 아닌 후보만 남긴다.
            new_candidates = [
                eid for eid in activate_event_ids
                if eid and eid in priority_of and eid not in active_list
            ]
            if new_candidates:
                # 전체 active(기존 active + 신규 후보)를 기준으로 최저 priority 그룹만 통과.
                existing_priorities = [
                    (events_info.get(aid) or {}).get("priority", 1) for aid in active_list
                ]
                combined_priorities = existing_priorities + [priority_of[eid] for eid in new_candidates]
                min_p = min(combined_priorities)
                threshold = min_p if min_p == 0 else min_p + 1
                new_candidates = [eid for eid in new_candidates if priority_of[eid] <= threshold]

            activated: list[str] = []
            for activate_event_id in new_candidates:
                new_ev_state = events_state.setdefault(activate_event_id, {})
                new_ev_state["stage"] = 1.0
                if activate_event_id in possible_ids:
                    possible_ids.remove(activate_event_id)
                active_list.append(activate_event_id)
                activated.append(activate_event_id)
            logger.debug("  [POST_ACTIVATE] active_event_ids=%s", active_list)
            return activated

        async def _advance_one(event_id: str, prev_stage: int, curr_stage: int) -> None:
            event_info = events_info.get(event_id, {})
            event_name = event_info.get("name", event_id)
            ev_state = events_state.setdefault(event_id, {})

            possible_events = _possible_events()

            # 요약/유사도 생성과 캐릭터 목표 생성은 서로의 결과에 의존하지 않으므로 병렬 호출
            (summary, similarity, activate_event_ids), _ = await asyncio.gather(
                self._generate_stage_summary(
                    event_name, prev_stage, curr_stage, history_so_far, possible_events=possible_events,
                ),
                self._update_char_goals(
                    char_states=layer2.get("char_states", {}),
                    characters=priv_data.get("characters", []),
                    event_name=event_name,
                    curr_stage=curr_stage,
                    target_ids=[i for i in scene_char_ids if i],
                ),
            )
            if summary:
                ev_state["stage_summary"] = summary
                ev_state["similarity"] = similarity

            _activate(activate_event_ids, possible_events)

        if stage_advances:
            await asyncio.gather(*[_advance_one(eid, ps, cs) for eid, ps, cs in stage_advances])
            return

        # 진행 중인 사건이 없는 경우: 요약 생성 없이 activate 여부만 확인
        possible_events = _possible_events()
        if not possible_events:
            return

        activate_event_ids = await self._check_event_activation(possible_events, history_so_far)
        activated_ids = _activate(activate_event_ids, possible_events)
        await asyncio.gather(*[
            self._update_char_goals(
                char_states=layer2.get("char_states", {}),
                characters=priv_data.get("characters", []),
                event_name=events_info.get(activated_id, {}).get("name", activated_id),
                curr_stage=1,
                target_ids=[i for i in scene_char_ids if i],
            )
            for activated_id in activated_ids
        ])


    async def _generate_stage_summary(
        self,
        event_name: str,
        prev_stage: int,
        curr_stage: int,
        history: list[dict],
        possible_events: list[dict] | None = None,
    ) -> tuple[str, int, list[str]]:  # 반환 타입을 Tuple로 정의하여 언패킹 호환성 확보

        import json
        import re
        from app.domains.game.services.story_manager import STAGE_NAMES

        # 단계 이름 변환
        prev_name = STAGE_NAMES[prev_stage] if 0 <= prev_stage < len(STAGE_NAMES) else str(prev_stage)
        curr_name = STAGE_NAMES[curr_stage] if 0 <= curr_stage < len(STAGE_NAMES) else str(curr_stage)

        # 최근 10턴 히스토리 텍스트화
        history_text = "\n".join(
            f"[Turn {h.get('turn')}] {_dlg_to_str(h.get('dialogue', []))[:60]} → {str(h.get('user_action', ''))[:40]}"
            for h in history[-10:]
        )

        possible_section = ""
        activate_field = ""
        if possible_events:
            _PLABEL = {0: "urgent", 1: "main", 2: "sub", 3: "daily"}
            ev_lines = "\n".join(
                f"- {e['event_id']} [{_PLABEL.get(e.get('priority', 1), 'main')}]: {e['name']} — {e.get('description', '')}"
                for e in possible_events
            )
            possible_section = (
                f"\n\nEvents whose occurrence conditions are met:\n{ev_lines}\n"
                f"Prefer events with a lower priority number (urgent > main > sub > daily), but choose whichever fits the flow naturally.\n"
                f"If any events are suitable to start now given the progress above, return their event_ids in activate_event_ids (multiple allowed); otherwise return an empty array."
            )
            activate_field = ', "activate_event_ids": []'

        prompt = (
            f"You are a scene summarizer for a visual-novel game.\n"
            f"The stage of event [{event_name}] has transitioned {prev_name} → {curr_name}.\n"
            f"Recent progress:\n{history_text or '(none)'}\n\n"
            f"summary: read the recent progress and concisely summarize the core of this stage within 500 characters, "
            f"written in the same language as the story content.\n\n"
            f"similarity: rate how closely the actual progress matches the original description, as an integer 0-100."
            f"{possible_section}\n\n"
            f'Return JSON only: {{"summary": "summary text (within 500 characters)", "similarity": 85{activate_field}}}'
        )

        try:
            raw, _ = await self.ai_service.generate_summary(prompt)

            # 정규표현식으로 JSON 블록 추출
            match = re.search(r'\{.*?\}', raw, re.DOTALL)

            if match:
                parsed_data = json.loads(match.group())

                summary = str(parsed_data.get("summary", ""))[:500]
                similarity = max(0, min(100, parsed_data.get("similarity", 0)))
                activate_event_ids = [str(eid) for eid in (parsed_data.get("activate_event_ids") or []) if eid]

                # 호출부에서 바로 언패킹할 수 있도록 소괄호 튜플()로 반환합니다.
                return (summary, similarity, activate_event_ids)

        except json.JSONDecodeError as e:
            logger.warning(f"Stage summary JSON parse failed for {event_name}: {e}\nRaw: {raw}")
        except Exception as e:
            logger.warning(f"Stage summary generation failed for {event_name}: {e}")

        # 실패 시 기본값 튜플 반환
        return ("", 0.0, [])

    async def _check_event_activation(
        self,
        possible_events: list[dict],
        history: list[dict],
    ) -> list[str]:
        """진행 중인 사건이 없을 때, 가능한 사건 중 활성화할 사건을 AI에게 질의."""
        import json
        import re

        history_text = "\n".join(
            f"[Turn {h.get('turn')}] {_dlg_to_str(h.get('dialogue', []))[:60]} → {str(h.get('user_action', ''))[:40]}"
            for h in history[-5:]
        )
        _PLABEL = {0: "urgent", 1: "main", 2: "sub", 3: "daily"}
        ev_lines = "\n".join(
            f"- {e['event_id']} [{_PLABEL.get(e.get('priority', 1), 'main')}]: {e['name']} — {e.get('description', '')}"
            for e in possible_events
        )

        prompt = (
            f"You are an event progression manager for a visual-novel game.\n"
            f"Recent progress:\n{history_text or '(none)'}\n\n"
            f"Events whose occurrence conditions are met:\n{ev_lines}\n"
            f"Prefer events with a lower priority number (urgent > main > sub > daily), but choose whichever fits the flow naturally.\n"
            f"If any events are suitable to start now given the progress above, return their event_ids in activate_event_ids (multiple allowed); otherwise return an empty array.\n"
            f'Return JSON only: {{"activate_event_ids": []}}'
        )

        try:
            raw, _ = await self.ai_service.generate_summary(prompt)
            match = re.search(r'\{.*?\}', raw, re.DOTALL)
            if match:
                parsed_data = json.loads(match.group())
                return [str(eid) for eid in (parsed_data.get("activate_event_ids") or []) if eid]
        except Exception as e:
            logger.warning(f"Event activation check failed: {e}")

        return []

    async def _update_char_goals(
        self,
        char_states: dict,
        characters: list[dict],
        event_name: str,
        curr_stage: int,
        target_ids: list[str] | None = None,
    ) -> None:
        """전체 캐릭터의 goals/plans를 단일 AI 호출로 생성."""
        await _update_char_goals_impl(
            self.ai_service,
            char_states=char_states,
            characters=characters,
            event_name=event_name,
            curr_stage=curr_stage,
            target_ids=target_ids,
        )

    _POSITION_RANK = {
        "center front": 0,
        "center rear": 1,
        "left front": 2,
        "right front": 2,
        "left rear": 3,
        "right rear": 3,
    }

    def _central_character_id(self, scene: dict, characters: list | None) -> str:
        """이번 턴 무대 위치(position)가 가장 중앙/전방인 캐릭터를 '사건의 중심 인물'로 판정.
        position 정보가 전혀 없으면(=background만 있거나 미설정) 주인공을 최후순위 폴백으로 쓴다."""
        best_id, best_rank = "", None
        for c in scene.get("characters_on_scene", []):
            pos = (c.get("current_state") or {}).get("position", "")
            rank = self._POSITION_RANK.get(pos)
            if rank is not None and (best_rank is None or rank < best_rank):
                best_id, best_rank = c.get("character_id", ""), rank
        if best_id:
            return best_id
        return next(
            (c.get("character_id", "") for c in (characters or []) if c.get("is_protagonist")),
            "",
        )

    async def _maybe_generate_session_event(
        self, layer2: dict, priv_data: dict, session_data: dict
    ) -> float:
        """자유플레이 중 사건 고갈 시 세션 전용 사건 1개를 생성·활성화한다.
        반환: AI 비용(KRW). 생성하지 않으면 0.0. (생성 개수 제한 없음.)
        - 콘텐츠 문서(contents_private)는 절대 변경하지 않는다.
        - 생성 사건은 layer2['session_events']와 (병합된) priv_data['events']에만 추가된다."""
        ws = layer2.get("world_state") or {}
        if ws.get("active_event_ids") or ws.get("possible_event_ids"):
            return 0.0  # 아직 진행 가능한 사건이 있음 — 생성 안 함
        session_events = layer2.setdefault("session_events", [])

        existing_names = [e.get("name", "") for e in priv_data.get("events", [])]
        current_scene = session_data.get("current_scene") or {}
        reference_texts = await self._retrieve_reference_scenes(
            content_id=session_data.get("content_id", ""),
            priv_data=priv_data,
            current_scene=current_scene,
        )
        try:
            ev, cost = await self._ai_generate_session_event(
                synopsis=session_data.get("synopsis") or priv_data.get("synopsis", ""),
                current_scene=current_scene,
                characters=priv_data.get("characters", []),
                existing_event_names=existing_names,
                reference_texts=reference_texts,
                game_language=session_data.get("game_language") or "ko",
            )
        except Exception as e:
            logger.warning(f"Session event generation failed: {e}")
            return 0.0

        if ev is None:
            # 개연성·당위성상 새 사건이 부자연스러움 — 생성 보류(비용만 반영).
            return cost

        eid = f"sess_ev_{len(session_events) + 1}"
        event = {
            "event_id": eid,
            "name": ev.get("name", ""),
            "description": ev.get("description", ""),
            "priority": 2,  # 서브
            "triggers": {},
            "allow_repeat": False,
            "scene_ids": [],
            "scene_stages": {},
            "stage_range": [],
        }
        session_events.append(event)
        priv_data["events"] = list(priv_data.get("events", [])) + [event]

        # 활성화: world_state에 진행 사건으로 등록(stage 1.0)
        events_state = ws.setdefault("events", {})
        events_state.setdefault(eid, {})["stage"] = 1.0
        active_list = ws.setdefault("active_event_ids", [])
        if eid not in active_list:
            active_list.append(eid)
        layer2["world_state"] = ws
        logger.info(f"Session event generated: {eid} '{event['name']}'")
        return cost

    async def _retrieve_reference_scenes(
        self, content_id: str, priv_data: dict, current_scene: dict,
    ) -> list[str]:
        """자유플레이 RAG와 동일하게 현재 상황과 유사한 원작 장면 본문을 검색해
        세션 사건 생성의 참고 컨텍스트로 반환한다. 실패/미설정 시 빈 리스트."""
        if not content_id:
            return []
        query_parts = []
        if current_scene.get("outcome_description"):
            query_parts.append(current_scene["outcome_description"])
        dlg = current_scene.get("dialogue") or []
        if dlg:
            query_parts.append(" ".join(d.get("speech", "") for d in dlg[:3]))
        query = " ".join(query_parts)[:500]
        if not query.strip():
            return []
        try:
            from app.shared.embedding_service import search_similar_scenes
            similar = await search_similar_scenes(content_id, query, top_k=3)
        except Exception as e:
            logger.warning(f"Session-event RAG retrieval failed: {e}")
            return []
        scenes_by_id = {s.get("scene_id"): s for s in priv_data.get("scenes", [])}
        context_text = priv_data.get("context", "")
        texts: list[str] = []
        for s in similar:
            meta = scenes_by_id.get(s.get("scene_id", ""))
            if not meta:
                continue
            off, sz = meta.get("offset", 0), meta.get("size", 0)
            if sz > 0 and context_text:
                texts.append(context_text[off:off + sz])
        return texts

    async def _ai_generate_session_event(
        self, synopsis: str, current_scene: dict, characters: list,
        existing_event_names: list, reference_texts: list, game_language: str,
    ) -> tuple[dict | None, float]:
        """자유플레이 이어가기용 짧은 사건 1개를 생성. (event_dict, cost_krw) 반환.
        개연성·당위성상 새 사건이 부자연스러우면 event_dict=None(생성 보류)."""
        import json
        from app.core.config import get_settings
        from app.models.monitor import gemini_cost_krw
        from app.shared.vertex_ai_service import _ensure_genai_init

        char_names = ", ".join(
            (c.get("static") or {}).get("name", "") for c in characters if (c.get("static") or {}).get("name")
        )
        outcome = current_scene.get("outcome_description") or ""
        reference_block = "\n---\n".join(t for t in reference_texts if t)[:3000]
        prompt = (
            "You are continuing an interactive visual-novel in free-play mode where the "
            "authored events are exhausted.\n"
            "First judge whether introducing a NEW event right now is plausible and "
            "warranted by the current situation (개연성·당위성). A new event should only "
            "arise when the story naturally calls for one — do NOT force an event when the "
            "current scene is a natural lull, a resolution, or would feel contrived.\n"
            "If warranted, create ONE short new event that naturally continues the story "
            "and gives the player something to do.\n\n"
            f"[Synopsis]\n{synopsis}\n\n"
            f"[Current situation]\n{outcome}\n\n"
            f"[Characters]\n{char_names}\n\n"
            f"[Reference scenes from the original story (stay consistent with tone/setting)]\n"
            f"{reference_block or '(none)'}\n\n"
            f"[Existing event names (do not duplicate)]\n{', '.join(existing_event_names) or '(none)'}\n\n"
            f"Write name and description in language code '{game_language}'.\n"
            'Respond only as JSON: {"should_generate": <true|false>, '
            '"name": "<short event title>", "description": "<1-2 sentence setup>"}'
        )

        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")
        response = await client.aio.models.generate_content(
            model=get_settings().vertex_ai_model, contents=prompt,
        )
        cost = gemini_cost_krw(getattr(response, "usage_metadata", None))
        match = re.search(r"\{.*\}", response.text, re.DOTALL)
        if not match:
            raise ValueError("No JSON in session-event response")
        data = json.loads(match.group())
        name = str(data.get("name", ""))[:80]
        if not data.get("should_generate", True) or not name:
            return None, cost  # 개연성·당위성 부족 — 사건 생성 보류
        return {"name": name, "description": str(data.get("description", ""))[:400]}, cost

    def _compute_bgm_hint(
        self, audio_settings: dict, layer2: dict, scene: dict, characters: list | None = None,
    ) -> dict | None:
        """우선순위: 이벤트 BGM > 중심 인물의 희노애락 테마 > 중심 인물의 다른 테마 > 메인 테마.
        중심 인물은 이번 턴 무대 위치(current_state.position)가 가장 중앙/전방인 캐릭터
        (AI가 매 턴 "사건의 중심" 인물에게 부여함) — 주인공(is_protagonist)은 위치 정보가
        전혀 없을 때만 쓰는 최후순위 폴백이다."""
        if not audio_settings:
            return None
        world = layer2.get("world_state", {})

        event_bgm = audio_settings.get("event_bgm", {})
        for eid in world.get("active_event_ids", []):
            if eid in event_bgm:
                return {"track_type": "event", "url": event_bgm[eid]["url"], "action": "play"}

        char_bgm = audio_settings.get("character_bgm", {})
        central_id = self._central_character_id(scene, characters)
        central_tracks = char_bgm.get(central_id) if central_id else None
        if central_tracks:
            _mood_map = {
                "happy": "희", "joy": "희", "excited": "희",
                "angry": "노", "rage": "노", "hostile": "노",
                "sad": "애", "sorrow": "애", "grief": "애",
                "neutral": "락", "calm": "락", "content": "락",
            }
            central_scene = next(
                (c for c in scene.get("characters_on_scene", []) if c.get("character_id") == central_id),
                None,
            )
            mood = (central_scene.get("current_state") or {}).get("mood", "neutral") if central_scene else "neutral"
            emotion_key = _mood_map.get(mood, mood)
            if emotion_key in central_tracks:
                return {"track_type": "character", "url": central_tracks[emotion_key]["url"], "action": "play"}
            for fallback_emotion in ("희", "노", "애", "락"):
                if fallback_emotion in central_tracks:
                    return {"track_type": "character", "url": central_tracks[fallback_emotion]["url"], "action": "play"}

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

    _CHAR_ID_RE = re.compile(
        r"\{?(char_[a-zA-Z0-9_]+|temp_\w+_[A-Z])(은|는|이|가|을|를|과|와|의|아|야|으로|로)?\}?"
    )

    def _npc_display_label(self, char: dict, char_states: dict, protagonist_id: Optional[str], game_language: str = "ko") -> str:
        """주인공→NPC 관계의 호칭으로 NPC 표시 이름 결정.
        호칭 > 실명 > 대명사 순으로 fallback."""
        static = char.get("static") or {}
        cid = char.get("character_id", "")
        rel = char_states.get(protagonist_id, {}).get("relationships", {}).get(cid, {})
        default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])
        honorific = (rel.get("호칭") or "").strip()
        if honorific and honorific != "미설정":
            return honorific
        name_i18n = static.get("name_i18n") or {}
        name = name_i18n.get(game_language) or static.get("name")
        return name or (
            default_terms["female"] if static.get("gender") == "female" else default_terms["male"]
        )

    def _build_display_labels(
        self, scene_data: dict, characters: list[dict], char_states: dict, player_nickname: str = "", game_language: str = "ko",
    ) -> dict[str, str]:
        """character_id → 표시 이름 매핑 반환 (characters_on_scene + 컨텐츠 전체 캐릭터)."""
        char_map = {c.get("character_id"): c for c in characters}
        protagonist_id = next(
            (c.get("character_id") for c in characters if c.get("is_protagonist")), None,
        )
        default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])
        labels: dict[str, str] = {}
        for char_on_scene in scene_data.get("characters_on_scene", []):
            cid = char_on_scene.get("character_id", "")
            if not cid or cid in labels:
                continue
            if player_nickname and cid == protagonist_id:
                labels[cid] = player_nickname
                continue
            temp_role = char_on_scene.get("temp_role")
            if temp_role:
                # NPC와 동일하게 주인공→단역 관계 호칭 우선, 이후 title→실명→role_hint→대명사
                rel = char_states.get(protagonist_id, {}).get("relationships", {}).get(cid, {})
                honorific = (rel.get("호칭") or "").strip()
                labels[cid] = (
                    (honorific if honorific and honorific != "미설정" else "")
                    or temp_role.get("title") or temp_role.get("name") or temp_role.get("role_hint")
                    or (default_terms["female"] if temp_role.get("gender") == "female" else default_terms["male"])
                )
                continue
            char = char_map.get(cid)
            if not char:
                continue
            labels[cid] = self._npc_display_label(char, char_states, protagonist_id, game_language)
        if player_nickname and protagonist_id and protagonist_id not in labels:
            labels[protagonist_id] = player_nickname
        for char in characters:
            cid = char.get("character_id", "")
            if cid and cid not in labels:
                labels[cid] = self._npc_display_label(char, char_states, protagonist_id, game_language)
        return labels

    def _build_display_scene_sp(
        self, scene_data: dict, raw_dialogue: list[dict], characters: list[dict],
        char_states: dict, protagonist_id: str | None,
        player_nickname: str = "", game_language: str = "ko",
    ) -> dict:
        """싱글플레이 display_scene 생성: character_id를 표시 이름으로 치환."""
        labels = self._build_display_labels(scene_data, characters, char_states, player_nickname, game_language)
        char_map = {c.get("character_id"): c for c in characters}
        for entries in (raw_dialogue, scene_data.get("choices") or []):
            for entry in entries:
                cid = entry.get("character_id", "")
                if cid and cid not in labels:
                    char = char_map.get(cid)
                    if char:
                        labels[cid] = self._npc_display_label(char, char_states, protagonist_id, game_language)
                    elif cid.startswith("temp_"):
                        labels[cid] = _label_from_temp_id(cid, game_language)

        _acl = lambda txt, **kw: self._apply_character_labels(
            txt, scene_data, characters, char_states, player_nickname, game_language,
            labels=labels, char_map=char_map, protagonist_id=protagonist_id, **kw,
        )
        display = dict(scene_data)
        display["situation"] = _acl(scene_data.get("situation", ""))
        display["dialogue"] = _dlg_entries_to_str(
            [{**e, "speech": _acl(e.get("speech", ""), speaker_id=e.get("character_id")),
              "action": _acl(e.get("action", ""), speaker_id=e.get("character_id"))}
             for e in raw_dialogue],
            labels,
        )
        display["choices"] = [
            {**c, "text": (
                f"{labels.get(c['character_id'], c['character_id'])}: {_acl(c.get('text', ''))}"
                if c.get("character_id") and c.get("character_id") != protagonist_id
                else _acl(c.get("text", ""))
            )}
            for c in scene_data.get("choices", [])
        ]
        display["outcome_description"] = _acl(scene_data.get("outcome_description") or "") or None
        return display

    def _apply_character_labels(
        self, text: str, scene_data: dict, characters: list[dict], char_states: dict,
        player_nickname: str = "", game_language: str = "ko", speaker_id: str | None = None,
        *, labels: dict[str, str] | None = None, char_map: dict[str, dict] | None = None,
        protagonist_id: str | None = _SENTINEL,
    ) -> str:
        """텍스트 내 character_id(char_*/temp_*)를 표시 이름으로 치환.
        speaker_id가 주어지면 해당 화자 시점의 호칭을 사용한다 (dialogue용).
        labels/char_map/protagonist_id를 전달하면 내부 재생성을 건너뛴다."""
        if not text:
            return text
        if labels is None:
            labels = self._build_display_labels(scene_data, characters, char_states, player_nickname, game_language)
        if char_map is None:
            char_map = {c.get("character_id"): c for c in characters}
        if protagonist_id is _SENTINEL:
            protagonist_id = next(
                (c.get("character_id") for c in characters if c.get("is_protagonist")), None,
            )
        default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])

        def _replace(match: re.Match) -> str:
            cid = match.group(1)
            particle = match.group(2) or ""
            label = None
            if speaker_id and speaker_id != protagonist_id and cid == protagonist_id:
                # NPC 화자가 주인공을 부를 때도 닉네임으로만 표기 (실명/이름/호칭 사용 안 함)
                label = player_nickname
            if not label:
                label = labels.get(cid)
            if not label:
                char = char_map.get(cid)
                if char:
                    label = self._npc_display_label(char, char_states, protagonist_id, game_language)
            if not label and cid.startswith("temp_"):
                label = _label_from_temp_id(cid, game_language)
            label = label or default_terms["male"]
            return label + _select_josa(label, particle)

        return _normalize_josa(self._CHAR_ID_RE.sub(_replace, text))

    _PAREN_RE = re.compile(r"[(（][^)）]*[)）]")

    # 지문(괄호 안 행동 묘사) 키워드 → TTS emotion 매핑. 매칭 없으면 current_state.mood 사용.
    _STAGE_DIRECTION_MOODS: dict[str, str] = {
        "웃": "happy", "미소": "happy", "기뻐": "happy",
        "화": "angry", "분노": "angry", "짜증": "angry", "노려": "angry",
        "한숨": "sad", "눈물": "sad", "울": "sad", "슬프": "sad",
        "놀라": "surprised", "당황": "surprised", "깜짝": "surprised",
        "차갑": "cold", "냉정": "cold",
    }

    def _compute_tts_configs(
        self, priv_data: dict, layer2: dict, scene: dict, raw_dialogue: list,
        player_nickname: str = "", game_language: str = "ko",
    ) -> list[dict]:
        characters = priv_data.get("characters", [])
        char_map = {c["character_id"]: c for c in characters}
        char_states = layer2.get("char_states", {})
        char_on_scene_map = {
            c.get("character_id", ""): c for c in scene.get("characters_on_scene", [])
        }

        configs = []
        for entry in (raw_dialogue or []):
            if not isinstance(entry, dict):
                continue
            cid = entry.get("character_id", "")
            speech = entry.get("speech", "").strip()
            action = entry.get("action", "").strip()

            char_on_scene = char_on_scene_map.get(cid)
            if char_on_scene is None:
                continue

            text = self._apply_character_labels(
                speech, scene, characters, char_states, player_nickname, game_language, speaker_id=cid,
            ) if speech else ""
            if not text:
                continue

            char = char_map.get(cid, {})
            static = char.get("static") if isinstance(char, dict) else getattr(char, "static", None)
            voice_profile = None
            gender = None
            age_group = None
            if isinstance(static, dict):
                voice_profile = static.get("voice_profile")
                gender = static.get("gender")
                age_group = static.get("age_group")
            elif static:
                vp = getattr(static, "voice_profile", None)
                if vp:
                    voice_profile = vp.model_dump() if hasattr(vp, "model_dump") else dict(vp)
                gender = getattr(static, "gender", None)
                age_group = getattr(static, "age_group", None)
            voice_profile = voice_profile or {}
            gender = getattr(gender, "value", gender)
            gender = gender if gender in ("male", "female") else "female"
            age_group = getattr(age_group, "value", age_group)
            if age_group not in ("불명", "아동", "청소년", "청년", "성인", "중년", "고령"):
                age_group = "성인"

            emotion = (char_on_scene.get("current_state") or {}).get("mood", "neutral")
            for keyword, mood in self._STAGE_DIRECTION_MOODS.items():
                if keyword in action:
                    emotion = mood
                    break

            configs.append({
                "character_id": cid,
                "text": text,
                "tone": voice_profile.get("tone", "활발"),
                "pitch": voice_profile.get("pitch", 0.0),
                "speed": voice_profile.get("speed", 1.0),
                "language": game_language,
                "gender": gender,
                "age_group": age_group,
                "emotion": emotion,
            })
        return configs

    async def _generate_scene(
        self,
        session_id: str,
        content_id: str,
        pub_data: dict,
        priv_data: dict,
        layer2_state: dict,
        choice_text: Optional[str],
        game_language: str = "ko",
        player_nickname: str = "",
        is_multiplayer: bool = False,
        prev_background_image_url: Optional[str] = None,
        prev_characters_on_scene: Optional[list[dict]] = None,
        uid: str = "",
        free_play: bool = False,
        timer: Optional[PhaseTimer] = None,
        settle_charge=None,
    ) -> tuple[dict, str, str, Optional[str], Optional[float], float]:
        """반환: (scene_data, raw_situation, raw_dialogue, referenced_scene_id, referenced_scene_position, ai_cost_krw, state_changes).
        state_changes는 Firestore current_scene에 저장하지 않고 호출자가 apply_state_changes에 사용하도록 별도 반환한다."""
        turn_count = layer2_state.get("turn_count", 0)

        stage_summary: Optional[str] = None
        if turn_count > 0:
            s = collect_stage_summaries(layer2_state)
            if s:
                stage_summary = s

        world_state_for_rag = layer2_state.setdefault("world_state", {})
        active_event_ids_rag = world_state_for_rag.get("active_event_ids", [])
        events_state = world_state_for_rag.setdefault("events", {})

        if free_play:
            # 자유 플레이: 벡터 유사도 검색으로 씬 청크 대체
            query_parts = []
            prev_scene = layer2_state.get("choices_history", [{}])[-1] if layer2_state.get("choices_history") else {}
            if prev_scene.get("outcome_description"):
                query_parts.append(prev_scene["outcome_description"])
            dlg = prev_scene.get("dialogue") or []
            if dlg:
                query_parts.append(" ".join(d.get("speech", "") for d in dlg[:3]))
            if choice_text:
                query_parts.append(choice_text)
            query = " ".join(query_parts)[:500]
            scene_chunks = []
            if query.strip():
                from app.shared.embedding_service import search_similar_scenes
                similar = await search_similar_scenes(content_id, query, top_k=3)
                # 임베딩은 scene_id만 찾는 데 사용하고, 본문은 항상 최신 전체 컨텍스트를
                # scene의 offset/size로 슬라이스해 가져온다 (Supabase에 저장된 text는 사용 안 함).
                scenes_by_id = {
                    s.get("scene_id"): s for s in priv_data.get("scenes", [])
                }
                context_text = priv_data.get("context", "")
                for s in similar:
                    sid = s.get("scene_id", "")
                    scene_meta = scenes_by_id.get(sid)
                    if not scene_meta:
                        continue
                    off = scene_meta.get("offset", 0)
                    sz = scene_meta.get("size", 0)
                    text = context_text[off:off + sz] if sz > 0 else ""
                    scene_chunks.append({
                        "scene_id": sid,
                        "event_id": scene_meta.get("event_id"),
                        "text": text,
                        "role": "reference",
                    })
        else:
            # 이벤트 기반 RAG
            current_stage = float(max(
                (events_state.get(eid, {}).get("stage", 1) for eid in active_event_ids_rag),
                default=1,
            ))
            last_scene_ids = {
                eid: events_state[eid]["last_scene_id"]
                for eid in active_event_ids_rag
                if events_state.get(eid, {}).get("last_scene_id") is not None
            }
            force_advance_event_ids = {
                eid for eid in active_event_ids_rag
                if events_state.get(eid, {}).get("stuck_count", 0) >= 1
            }
            scene_chunks = await self.rag_service.fetch_scene_chunks(
                content_id=content_id,
                event_ids=active_event_ids_rag,
                current_stage=current_stage,
                last_scene_ids=last_scene_ids,
                force_advance_event_ids=force_advance_event_ids,
            )
            context_text = priv_data.get("context", "")
            if context_text and scene_chunks:
                for chunk in scene_chunks:
                    off = chunk.get("offset", 0)
                    sz = chunk.get("size", 0)
                    if sz > 0:
                        chunk["text"] = context_text[off:off + sz]

            for chunk in scene_chunks:
                eid = chunk.get("event_id")
                if last_scene_ids.get(eid) == chunk.get("scene_id"):
                    last_position = events_state.get(eid, {}).get("last_scene_position")
                    if last_position is not None:
                        chunk["last_position"] = last_position

            chunks_by_event: dict[str, list[dict]] = {}
            for chunk in scene_chunks:
                chunks_by_event.setdefault(chunk.get("event_id"), []).append(chunk)
            for eid, group in chunks_by_event.items():
                anchor = next((c for c in group if c.get("role") == "anchor"), None)
                adjacent = next((c for c in group if c.get("role") == "adjacent"), None)
                if not anchor or not adjacent:
                    continue
                anchor_text = anchor.get("text", "")
                adjacent_text = adjacent.get("text", "")
                if len(anchor_text) + len(adjacent_text) <= SCENE_CHUNK_BUDGET_CHARS:
                    continue
                position = events_state.get(eid, {}).get("last_scene_position")
                position = max(0.0, min(1.0, float(position))) if isinstance(position, (int, float)) else 0.0
                anchor["text"] = anchor_text[int(len(anchor_text) * position):]
                adjacent["text"] = adjacent_text[:int(len(adjacent_text) * position)]

        if timer:
            timer.mark("rag")

        state_snapshot = self.state_memory.snapshot(layer2_state)
        system_prompt, user_msg = self.context_builder.build_game_prompt(
            characters=priv_data.get("characters", []),
            background=priv_data.get("background", {}),
            is_adult=pub_data.get("is_adult", False),
            layer2_state=layer2_state,
            state_snapshot=state_snapshot,
            events=priv_data.get("events", []),
            choice_text=choice_text,
            scene_chunks=scene_chunks,
            stage_summary=stage_summary,
            game_rules=priv_data.get("game_rules", ""),
            scenes_meta=priv_data.get("scenes", []),
            game_language=game_language,
            is_multiplayer=is_multiplayer,
            prev_characters_on_scene=prev_characters_on_scene,
        )
        if timer:
            timer.add_fields(context_size_fields(
                layer2_state=layer2_state,
                state_snapshot=state_snapshot,
                scene_chunks=scene_chunks,
                system_prompt=system_prompt,
                user_message=user_msg,
            ))

        # 디버그용: 프롬프트에 포함된 캐릭터 목록
        active_event_ids_set = set(world_state_for_rag.get("active_event_ids", []))
        _scenes_meta = priv_data.get("scenes", [])
        _chars_to_show = self.context_builder._resolve_active_characters(
            priv_data.get("characters", []), active_event_ids_set,
            _scenes_meta, prev_characters_on_scene,
            events=priv_data.get("events", []),
        )
        _canonical_names: list[str] = []
        for s in _scenes_meta:
            if s.get("event_id") in active_event_ids_set:
                _canonical_names.extend(s.get("canonical_characters") or [])

        try:
            scene_data, ai_cost_krw = await self.ai_service.generate_scene(system_prompt, user_msg, is_adult=pub_data.get("is_adult", False))
        except ContentSafetyError as e:
            logger.warning(f"Scene generation blocked by safety filter (session={session_id}, is_adult={pub_data.get('is_adult', False)})")
            scene_data = _safety_fallback_scene()
            ai_cost_krw = 0.0
            if e.is_violation and uid:
                # viol = record_safety_ban(self.db, uid)
                # scene_data["warning_message"] = viol["warning"]
                scene_data["warning_message"] = "콘텐츠 안전 정책에 의해 거부되었습니다."
        if timer:
            timer.mark("ai")
        scene_data["scene_id"] = str(uuid.uuid4())[:8]
        scene_data.pop("status", None)

        # 참고한 씬 원문과 진행 위치를 사건 상태에 기록 → 다음 턴 씬 청크 선택/위치 안내에 반영
        referenced_scene_id = scene_data.pop("referenced_scene_id", None)
        referenced_scene_position = scene_data.pop("referenced_scene_position", None)
        if free_play:
            # 자유 플레이는 사건 진행 개념이 없으므로, AI 자체 보고 대신
            # RAG 벡터 검색이 선택한 최상위 씬을 그대로 디버그 참조 씬으로 사용
            referenced_scene_id = scene_chunks[0]["scene_id"] if scene_chunks else None
            referenced_scene_position = None
            logger.info(f"Free play RAG scene selected (session={session_id}, scene_id={referenced_scene_id})")
        elif referenced_scene_id:
            referenced_chunk = next(
                (c for c in scene_chunks if c.get("scene_id") == referenced_scene_id), None,
            )
            if referenced_chunk:
                ev_state = events_state.setdefault(referenced_chunk["event_id"], {})
                prev_scene_id = ev_state.get("last_scene_id")
                prev_position = ev_state.get("last_scene_position")
                new_position = (
                    max(0.0, min(1.0, float(referenced_scene_position)))
                    if isinstance(referenced_scene_position, (int, float)) else None
                )
                # 같은 씬을 진행 없이 다시 참조하면 정체로 간주 → 다음 턴 다음 단계 씬 강제 공급
                if (
                    referenced_scene_id == prev_scene_id
                    and new_position is not None and prev_position is not None
                    and new_position <= prev_position
                ):
                    ev_state["stuck_count"] = ev_state.get("stuck_count", 0) + 1
                else:
                    ev_state["stuck_count"] = 0
                ev_state["last_scene_id"] = referenced_scene_id
                if new_position is not None:
                    ev_state["last_scene_position"] = new_position

        content_char_ids = [
            c.get("character_id", "") for c in priv_data.get("characters", [])
        ]
        scene_data = self.temp_char.resolve_scene_characters(
            scene_data=scene_data,
            content_character_ids=content_char_ids,
        )

        # AI가 판단한 temp→real 병합 처리
        char_links = scene_data.pop("char_links", None) or []
        _protagonist_id = next(
            (c.get("character_id") for c in priv_data.get("characters", []) if c.get("is_protagonist")),
            None,
        )
        _content_id_set = set(content_char_ids)
        _known_char_ids = set(layer2_state.get("known_char_ids") or [])
        for link in char_links:
            temp_id = link.get("temp_char_id", "")
            real_id = link.get("real_char_id", "")
            if not (temp_id.startswith("temp_") and real_id in _content_id_set
                    and real_id != _protagonist_id and real_id not in _known_char_ids):
                if temp_id or real_id:
                    logger.warning(f"char_links rejected ({temp_id}→{real_id}): invalid or already-known target")
                continue
            try:
                self._merge_char_state(layer2_state, scene_data, temp_id, real_id)
            except Exception as e:
                logger.warning(f"char_links merge failed ({temp_id}→{real_id}): {e}")

        # 이번 씬 등장 콘텐츠 캐릭터를 알려진 목록에 누적
        _known_char_ids |= {
            c.get("character_id", "") for c in scene_data.get("characters_on_scene", [])
            if not c.get("character_id", "").startswith("temp_")
        } - {_protagonist_id or ""}
        layer2_state["known_char_ids"] = list(_known_char_ids)

        # 다음 장면 생성 시 과거 이력 참조 필요도 (0.0~1.0)
        history_reference_need = scene_data.pop("history_reference_need", 0.0)
        try:
            layer2_state["history_reference_need"] = max(0.0, min(1.0, float(history_reference_need)))
        except (TypeError, ValueError):
            layer2_state["history_reference_need"] = 0.0

        state_changes = scene_data.pop("state_changes", {})

        # 싱글플레이: 플레이어 character_id 이외의 choice는 NPC 행동으로 분리하여 다음 씬에 반영
        _protagonist_id = next(
            (c.get("character_id") for c in priv_data.get("characters", []) if c.get("is_protagonist")), None,
        )
        _player_choices: list = []
        _npc_by_char: dict[str, list] = {}
        for _c in scene_data.get("choices", []):
            _cid = _c.get("character_id")
            if _cid and _protagonist_id and _cid != _protagonist_id:
                _npc_by_char.setdefault(_cid, []).append(_c)
            else:
                _player_choices.append(_c)
        scene_data["npc_actions"] = [
            {"character_id": _cid, "text": _weighted_npc_choice(_cs).get("text", "")}
            for _cid, _cs in _npc_by_char.items()
        ]
        scene_data["choices"] = _player_choices

        if "background_image_url" not in scene_data and prev_background_image_url:
            scene_data["background_image_url"] = prev_background_image_url

        # choices_history 저장용 원문(character_id 기준) situation/dialogue
        raw_situation = scene_data.get("situation", "")
        raw_dialogue = scene_data.get("dialogue") or []

        # character_id를 표시 이름으로 치환한 display_scene 생성
        _chars = priv_data.get("characters", [])
        _states = layer2_state.get("char_states", {})
        display_scene = self._build_display_scene_sp(
            scene_data, raw_dialogue, _chars, _states, _protagonist_id, player_nickname, game_language,
        )

        # AI 호출과 겹쳐 돌던 코인 차감을 여기서 확정한다. 씬을 저장하기 전에 확인해야
        # 차감이 실패한 턴의 씬이 세션에 남아 무료로 노출되지 않는다(실패는 전파).
        if settle_charge is not None:
            await settle_charge()

        # current_scene + display_scene을 한 번의 update로 저장 (왕복 절반으로 축소)
        self._session_ref(session_id).update({
            "current_scene": scene_data,
            "display_scene": display_scene,
            "scene_status": SceneStatus.READY.value,
            "updated_at": _now(),
        })

        display_scene["_debug_canonical_characters"] = sorted(set(_canonical_names))
        display_scene["_debug_chars_to_show"] = [
            c.get("character_id", "") for c in _chars_to_show
        ]
        return display_scene, raw_situation, raw_dialogue, referenced_scene_id, referenced_scene_position, ai_cost_krw, state_changes

    # ── v4.0 LLM 응답 분할 생성기 (Split Pipeline) ──────────────────

    async def next_scene_split_stream(self, uid: str, req: GameNextRequest):
        """[실험적 기능 - 현재 미사용] SSE 스트리밍으로 5개 구성요소 분할 생성.

        OUTCOME, SITUATION, DIALOG, CHOICE, STATUS를 병렬 생성하여 점진적으로 전송.

        알려진 이슈:
        - 응답 토큰이 작아 오버헤드 대비 성능 향상 체감 어려움
        - 간헐적으로 구성요소 누락 발생 (파싱 실패)
        - 현재 프론트엔드에서 REST API 사용 중

        향후 개선:
        - 재시도 로직 강화
        - 파싱 안정성 개선
        - 대용량 응답에서만 선택적 사용
        """
        import json as _json
        from app.models.game_split import OutputMode, SplitStreamPacket

        ctx = await self._prepare_next_scene(uid, req)
        if "early_return" in ctx:
            yield f"data: {_json.dumps({'type': 'early_return', 'data': ctx['early_return']})}\n\n"
            return

        session_ref = ctx["session_ref"]
        settle_charge = ctx["settle_charge"]
        req_type = ctx["req_type"]

        try:
            result_out: dict = {}
            async for sse_packet in self._generate_split_ai(
                ctx, req.session_id, result_out,
            ):
                yield sse_packet

            # 후처리 동기 실행 — 완료 후에야 complete 패킷 전송
            yield f"data: {_json.dumps({'type': 'post_processing'})}\n\n"
            # AI 생성이 끝났으니 겹쳐 돌던 차감을 확정한다(실패는 아래 except로).
            ctx["coin_tx"], ctx["coin_spent"] = await settle_charge()
            post_result = await self._post_process_scene(
                uid, req, ctx,
                result_out["scene_data"],
                result_out["raw_dialogue"],
                result_out.get("referenced_scene_id"),
                result_out.get("referenced_scene_position"),
                result_out["ai_cost_krw"],
                result_out["state_changes"],
            )

            yield f"data: {_json.dumps({'type': 'complete', 'status': 'success', 'data': post_result}, ensure_ascii=False)}\n\n"

        except Exception as e:
            logger.error(f"Split stream error: {e}")
            self.monitor.log_request(uid, req_type, success=False, content_id=ctx["content_id"])
            try:
                coin_tx, coin_spent = await settle_charge()
            except Exception:
                coin_tx, coin_spent = None, 0
            if coin_tx:
                try:
                    self.credit.apply_coin(
                        uid=uid, amount=coin_spent,
                        tx_type=TransactionType.CUSTOM_TEXT_REFUND
                        if ctx["is_custom"] else TransactionType.TEXT_REFUND,
                        content_id=ctx["content_id"],
                    )
                except Exception as refund_err:
                    logger.error(f"Coin rollback failed: {refund_err}")
            session_ref.update({
                "scene_status": SceneStatus.ERROR.value,
                "updated_at": _now(),
            })
            yield f"data: {_json.dumps({'type': 'error', 'message': str(e)})}\n\n"

    async def _generate_split_ai(
        self,
        ctx: dict,
        session_id: str,
        result_out: dict,
    ):
        """[실험적 기능] 5개 구성요소 분할 AI 생성 + SSE yield.

        Phase 1: Situation(스트리밍) + Outcome(turn>1) + Dialog 병렬
        Phase 2: Situation 완료 후 Choice + Status 병렬
        결과를 result_out dict에 저장.

        알려진 이슈:
        - JSON 파싱 실패 시 재시도(2회)하지만 간헐적 누락 발생
        - CHOICE 생성 실패 시 기본 선택지 반환
        - 작은 응답에서는 오버헤드가 더 큼

        향후 개선 방향:
        - 구조화된 출력(structured output) 적용으로 파싱 안정성 개선
        - 응답 크기 기반 자동 분할/통합 선택
        - 재시도 로직 강화
        """
        import json as _json
        from app.models.game_split import OutputMode, SplitStreamPacket

        priv_data = ctx["priv_data"]
        pub_data = ctx["pub_data"]
        layer2_state = ctx["layer2"]
        choice_text = ctx["choice_text"]
        is_adult = pub_data.get("is_adult", False)
        game_language = ctx["session_data"].get("game_language") or "ko"
        is_multiplayer = ctx["session_data"].get("max_players", 1) > 1
        prev_characters_on_scene = (ctx["session_data"].get("current_scene") or {}).get("characters_on_scene")
        free_play = ctx["is_free_play"]

        turn_id = str(uuid.uuid4())[:8]
        turn_count = layer2_state.get("turn_count", 0) + 1

        stage_summary = collect_stage_summaries(layer2_state) if turn_count > 1 else None
        world_state_for_rag = layer2_state.setdefault("world_state", {})
        active_event_ids_rag = world_state_for_rag.get("active_event_ids", [])
        events_state = world_state_for_rag.setdefault("events", {})

        # ── Scene Chunks (RAG) ──
        if free_play:
            query_parts = []
            prev_scene = layer2_state.get("choices_history", [{}])[-1] if layer2_state.get("choices_history") else {}
            if prev_scene.get("outcome_description"):
                query_parts.append(prev_scene["outcome_description"])
            dlg = prev_scene.get("dialogue") or []
            if dlg:
                query_parts.append(" ".join(d.get("speech", "") for d in dlg[:3]))
            if choice_text:
                query_parts.append(choice_text)
            query = " ".join(query_parts)[:500]
            scene_chunks = []
            if query.strip():
                from app.shared.embedding_service import search_similar_scenes
                similar = await search_similar_scenes(ctx["content_id"], query, top_k=3)
                scenes_by_id = {s.get("scene_id"): s for s in priv_data.get("scenes", [])}
                context_text = priv_data.get("context", "")
                for s in similar:
                    sid = s.get("scene_id", "")
                    scene_meta = scenes_by_id.get(sid)
                    if not scene_meta:
                        continue
                    off = scene_meta.get("offset", 0)
                    sz = scene_meta.get("size", 0)
                    text = context_text[off:off + sz] if sz > 0 else ""
                    scene_chunks.append({"scene_id": sid, "event_id": scene_meta.get("event_id"), "text": text, "role": "reference"})
        else:
            current_stage = float(max(
                (events_state.get(eid, {}).get("stage", 1) for eid in active_event_ids_rag),
                default=1,
            ))
            last_scene_ids = {
                eid: events_state[eid]["last_scene_id"]
                for eid in active_event_ids_rag
                if events_state.get(eid, {}).get("last_scene_id") is not None
            }
            force_advance_event_ids = {
                eid for eid in active_event_ids_rag
                if events_state.get(eid, {}).get("stuck_count", 0) >= 1
            }
            scene_chunks = await self.rag_service.fetch_scene_chunks(
                content_id=ctx["content_id"],
                event_ids=active_event_ids_rag,
                current_stage=current_stage,
                last_scene_ids=last_scene_ids,
                force_advance_event_ids=force_advance_event_ids,
            )
            context_text = priv_data.get("context", "")
            if context_text and scene_chunks:
                for chunk in scene_chunks:
                    off = chunk.get("offset", 0)
                    sz = chunk.get("size", 0)
                    if sz > 0:
                        chunk["text"] = context_text[off:off + sz]

        # ── 공통 Prompt Prefix 생성 ──
        state_snapshot = self.state_memory.snapshot(layer2_state)
        _context_metrics_recorded = False

        def _get_mode_prompt(mode: OutputMode):
            nonlocal _context_metrics_recorded
            system_prompt, user_message = self.context_builder.build_split_prompt(
                output_mode=mode.value,
                characters=priv_data.get("characters", []),
                background=priv_data.get("background", {}),
                is_adult=is_adult,
                layer2_state=layer2_state,
                state_snapshot=state_snapshot,
                events=priv_data.get("events", []),
                choice_text=choice_text,
                scene_chunks=scene_chunks,
                stage_summary=stage_summary,
                game_rules=priv_data.get("game_rules", ""),
                scenes_meta=priv_data.get("scenes", []),
                game_language=game_language,
                is_multiplayer=is_multiplayer,
                prev_characters_on_scene=prev_characters_on_scene,
            )
            if timer and not _context_metrics_recorded:
                timer.add_fields(context_size_fields(
                    layer2_state=layer2_state,
                    state_snapshot=state_snapshot,
                    scene_chunks=scene_chunks,
                    system_prompt=system_prompt,
                    user_message=user_message,
                ))
                _context_metrics_recorded = True
            return system_prompt, user_message

        # ── [Phase 1] Situation(스트리밍) + Outcome + Dialog 병렬 ──

        async def _gen_outcome():
            if turn_count <= 1:
                return "", 0.0
            sys_p, usr_msg = _get_mode_prompt(OutputMode.OUTCOME)
            try:
                txt, cost = await self.ai_service.generate_split_mode(sys_p, usr_msg, is_adult=is_adult)
                return txt.strip(), cost
            except Exception as e:
                logger.warning(f"Outcome split generation failed: {e}")
                return "", 0.0

        async def _gen_dialog():
            sys_p, usr_msg = _get_mode_prompt(OutputMode.DIALOG)
            try:
                txt, cost = await self.ai_service.generate_split_mode(sys_p, usr_msg, is_adult=is_adult)
                return txt.strip(), cost
            except Exception as e:
                logger.warning(f"Dialog split generation failed: {e}")
                return "", 0.0

        task_outcome = asyncio.create_task(_gen_outcome())
        task_dialog = asyncio.create_task(_gen_dialog())

        sys_p_sit, usr_msg_sit = _get_mode_prompt(OutputMode.SITUATION)
        full_situation = ""
        _protagonist_id = next(
            (c.get("character_id") for c in priv_data.get("characters", []) if c.get("is_protagonist")),
            None,
        )
        labels = self._build_display_labels(
            {}, priv_data.get("characters", []), layer2_state.get("char_states", {}),
            ctx["session_data"].get("player_nickname", ""), game_language,
        )
        char_map = {c.get("character_id"): c for c in priv_data.get("characters", [])}

        _acl = lambda txt, **kw: self._apply_character_labels(
            txt, {}, priv_data.get("characters", []), layer2_state.get("char_states", {}),
            ctx["session_data"].get("player_nickname", ""), game_language,
            labels=labels, char_map=char_map, protagonist_id=_protagonist_id, **kw,
        )

        total_ai_cost = 0.0

        try:
            async for delta, final_res in self.ai_service.stream_situation(sys_p_sit, usr_msg_sit, is_adult=is_adult):
                if delta:
                    full_situation += delta
                    yield f"data: {SplitStreamPacket(sessionId=session_id, turnId=turn_id, outputMode=OutputMode.SITUATION, status='streaming', content=_acl(full_situation)).model_dump_json()}\n\n"
                elif final_res:
                    raw_sit, sit_cost = final_res
                    full_situation = _acl(raw_sit)
                    total_ai_cost += sit_cost
        except Exception as e:
            logger.error(f"Situation streaming error: {e}")
            full_situation = "상황을 불러오는 중입니다."

        yield f"data: {SplitStreamPacket(sessionId=session_id, turnId=turn_id, outputMode=OutputMode.SITUATION, status='success', content=full_situation).model_dump_json()}\n\n"

        raw_outcome, outcome_cost = await task_outcome
        raw_dialog_txt, dialog_cost = await task_dialog
        total_ai_cost += outcome_cost + dialog_cost

        labels = self._build_display_labels(
            {}, priv_data.get("characters", []), layer2_state.get("char_states", {}),
            ctx["session_data"].get("player_nickname", ""), game_language,
        )

        dialogue_list = []
        if raw_dialog_txt:
            for line in raw_dialog_txt.splitlines():
                line_str = line.strip()
                if not line_str:
                    continue
                if ":" in line_str:
                    cname, speech = line_str.split(":", 1)
                    raw_cid = cname.strip()
                    dialogue_list.append({"character_id": raw_cid, "speech": speech.strip()})
                else:
                    dialogue_list.append({"character_id": "", "speech": line_str})

        formatted_dialogue = [
            {**e, "character_id": labels.get(e["character_id"], e["character_id"])}
            for e in dialogue_list
        ]

        yield f"data: {SplitStreamPacket(sessionId=session_id, turnId=turn_id, outputMode=OutputMode.OUTCOME, status='success', content=raw_outcome).model_dump_json()}\n\n"
        yield f"data: {SplitStreamPacket(sessionId=session_id, turnId=turn_id, outputMode=OutputMode.DIALOG, status='success', content=formatted_dialogue).model_dump_json()}\n\n"



        # ── [Phase 2] Choice & Status 병렬 생성 ──
        async def _gen_choice():
            sys_p, usr_msg = _get_mode_prompt(OutputMode.CHOICE)
            for attempt in range(2):
                try:
                    txt, cost = await self.ai_service.generate_split_mode(sys_p, usr_msg, is_adult=is_adult)
                    match = re.search(r"\{.*\}", txt, re.DOTALL)
                    if match:
                        data = _json.loads(match.group())
                        choices_data = data.get("choices", [])
                        if choices_data:
                            return choices_data, cost
                except Exception as e:
                    logger.warning(f"Choice split generation attempt {attempt+1} failed: {e}")
            return [
                {"choice_id": 1, "text": "다음 상황을 지켜본다.", "type": "normal"},
                {"choice_id": 2, "text": "대화를 이어간다.", "type": "normal"},
            ], 0.0

        async def _gen_status():
            sys_p, usr_msg = _get_mode_prompt(OutputMode.STATUS)
            for attempt in range(2):
                try:
                    txt, cost = await self.ai_service.generate_split_mode(sys_p, usr_msg, is_adult=is_adult)
                    match = re.search(r"\{.*\}", txt, re.DOTALL)
                    if match:
                        data = _json.loads(match.group())
                        return data, cost
                except Exception as e:
                    logger.warning(f"Status split generation attempt {attempt+1} failed: {e}")
            return {"state_changes": {}}, 0.0

        choices_res, status_res = await asyncio.gather(_gen_choice(), _gen_status())
        choices_list, choice_cost = choices_res
        status_data, status_cost = status_res
        total_ai_cost += choice_cost + status_cost

        _protagonist_id = next(
            (c.get("character_id") for c in priv_data.get("characters", []) if c.get("is_protagonist")),
            None,
        )
        _acl = lambda txt, **kw: self._apply_character_labels(
            txt, {}, priv_data.get("characters", []), layer2_state.get("char_states", {}),
            ctx["session_data"].get("player_nickname", ""), game_language,
            labels=labels, protagonist_id=_protagonist_id, **kw,
        )
        formatted_choices = [
            {
                **c,
                "text": (
                    f"{labels.get(c['character_id'], c['character_id'])}: {_acl(c.get('text', ''))}"
                    if c.get("character_id") and c.get("character_id") != _protagonist_id
                    else _acl(c.get("text", ""))
                )
            }
            for c in choices_list
        ]

        yield f"data: {SplitStreamPacket(sessionId=session_id, turnId=turn_id, outputMode=OutputMode.CHOICE, status='success', content=formatted_choices).model_dump_json()}\n\n"
        yield f"data: {SplitStreamPacket(sessionId=session_id, turnId=turn_id, outputMode=OutputMode.STATUS, status='success', content=status_data).model_dump_json()}\n\n"


        # ── 결과 조립 (result_out에 저장) ──
        state_changes = status_data.get("state_changes", status_data) if isinstance(status_data, dict) else {}
        referenced_scene_id = status_data.get("referenced_scene_id") if isinstance(status_data, dict) else None
        referenced_scene_position = status_data.get("referenced_scene_position") if isinstance(status_data, dict) else None

        prev_scene = ctx["session_data"].get("current_scene") or {}
        prev_background_image_url = prev_scene.get("background_image_url")

        scene_data = {
            "scene_id": turn_id,
            "situation": full_situation,
            "outcome_description": raw_outcome,
            "dialogue": dialogue_list,
            "choices": choices_list,
            "characters_on_scene": [],
            "npc_actions": [],
        }
        if prev_background_image_url:
            scene_data["background_image_url"] = prev_background_image_url

        content_char_ids = [
            c.get("character_id", "") for c in priv_data.get("characters", [])
        ]
        scene_data = self.temp_char.resolve_scene_characters(
            scene_data=scene_data,
            content_character_ids=content_char_ids,
        )

        _protagonist_id = next(
            (c.get("character_id") for c in priv_data.get("characters", []) if c.get("is_protagonist")),
            None,
        )
        display_scene = self._build_display_scene_sp(
            scene_data, dialogue_list, priv_data.get("characters", []),
            layer2_state.get("char_states", {}), _protagonist_id,
            ctx["session_data"].get("player_nickname", ""), game_language,
        )

        audio_settings = priv_data.get("audio_settings", {})
        bgm_hint = self._compute_bgm_hint(audio_settings, layer2_state, scene_data, priv_data.get("characters", []))

        # _resolved는 next_scene에서만 존재 (start_game에서는 None)
        custom_text = ctx.get("_resolved", {}).get("custom_text") if ctx.get("_resolved") else None
        sfx_hints = self._compute_sfx_hints([], custom_text, audio_settings)

        tts_configs = self._compute_tts_configs(
            priv_data, layer2_state, scene_data, dialogue_list,
            player_nickname=ctx["session_data"].get("player_nickname", ""),
            game_language=game_language,
        )

        display_scene["bgm_hint"] = bgm_hint
        display_scene["sfx_hints"] = sfx_hints
        display_scene["tts_configs"] = tts_configs

        # Firestore에 current_scene 및 display_scene 저장
        self._session_ref(session_id).update({
            "current_scene": scene_data,
            "display_scene": display_scene,
            "scene_status": SceneStatus.READY.value,
            "updated_at": _now(),
        })

        result_out["scene_data"] = display_scene
        result_out["raw_dialogue"] = dialogue_list
        result_out["referenced_scene_id"] = referenced_scene_id
        result_out["referenced_scene_position"] = referenced_scene_position
        result_out["ai_cost_krw"] = total_ai_cost
        result_out["state_changes"] = state_changes
        result_out["bgm_hint"] = bgm_hint
        result_out["sfx_hints"] = sfx_hints
        result_out["tts_configs"] = tts_configs



    def _should_show_rating(self, session_id: str, uid: str, content_id: str, turn: int, pub_data: dict, layer2: dict) -> bool:
        # 저렴한 조건(팝업 횟수·턴 임계값·최소 경과시간)을 먼저 걸러 대부분의 턴에서
        # Firestore read(_rating_eligible)를 건너뛴다.
        try:
            popup_count = layer2.get("rating_popup_count", 0)
            if popup_count >= 3:
                return False
            thresholds = [5, 15, 25]
            threshold = thresholds[popup_count] if popup_count < len(thresholds) else 999
            if turn < threshold:
                return False
            if popup_count == 0:
                started_at = layer2.get("session_started_at")
                if started_at and isinstance(started_at, datetime):
                    if (_now() - started_at).total_seconds() < 60:
                        return False
            if not _rating_eligible(self.db, content_id, uid, pub_data):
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

    def _update_play_stats(self, uid: str, content_id: str, is_new_session: bool = False) -> None:
        try:
            pub_ref = self._content_pub_ref(content_id)
            updates = {"plays_today": Increment(1), "updated_at": _now()}
            if is_new_session:
                updates["play_count"] = Increment(1)
                # 최초 플레이 여부는 세션 시작 시에만 판정 — 계속 이어지는 턴마다 재확인할 필요 없음
                play_ref = (
                    self.db.collection("plays")
                    .document(content_id)
                    .collection("users")
                    .document(uid)
                )
                is_first_play = not play_ref.get().exists
                if is_first_play:
                    play_ref.set({"uid": uid, "first_played_at": _now()})
                    updates["unique_user_count"] = Increment(1)
                    updates["new_users_today"] = Increment(1)
            pub_ref.update(updates)

            # if is_new_session or is_first_play:
            #     author_uid = (pub_ref.get().to_dict() or {}).get("author_uid", "")
            #     if author_uid:
            #         from app.domains.content.services.content_service import check_and_upgrade_creator_grade
            #         try:
            #             check_and_upgrade_creator_grade(author_uid, self.db)
            #         except Exception:
            #             pass
        except Exception as e:
            logger.warning(f"Play stats update failed: {e}")

    async def start_game_stream(self, uid: str, req: GameStartRequest):
        """[실험적 기능 - 현재 미사용] 게임 시작 SSE 스트리밍 버전.

        next_scene_split_stream과 동일한 이슈로 현재 프론트엔드에서 REST API 사용 중.
        """
        import json as _json
        
        try:
            # start_game과 동일한 초기화
            assert_not_banned(self.db, uid)
            content_id = req.content_id
            pub_data, priv_data = load_content(self.db, content_id)

            user_data = self.db.collection("users").document(uid).get().to_dict() or {}
            slot_limit = _get_save_slot_limit(user_data)
            game_language = user_data.get("game_language") or "ko"
            
            existing_count = len(
                self.db.collection("gameSessions")
                .where("players", "array_contains", uid)
                .limit(slot_limit)
                .get()
            )
            if existing_count >= slot_limit:
                yield f"data: {_json.dumps({'type': 'error', 'message': 'SESSION_SLOTS_FULL'})}\n\n"
                return

            session_id = str(uuid.uuid4())
            now = _now()

            characters = priv_data.get("characters", [])
            events = priv_data.get("events", [])
            char_states = self.story_manager.init_char_states(
                characters, priv_data.get("initial_relations", [])
            )
            protagonist = next((c for c in characters if c.get("is_protagonist")), None)
            protagonist_name = (protagonist.get("static") or {}).get("name", "") if protagonist else ""
            protagonist_id = protagonist.get("character_id", "") if protagonist else ""
            intro_event = self.story_manager.find_intro_event(events, [protagonist_id])
            intro_world = intro_event.get("world_state") if intro_event else None
            world_state = self.story_manager.init_world_state(events, initial_world=intro_world)
            self.story_manager.activate_intro_event(
                events, world_state, char_states,
                intro_event_id=intro_event.get("event_id") if intro_event else None,
                active_char_ids=[protagonist_id] if protagonist_id else None,
            )

            player_nickname = user_data.get("nickname", "")
            selected_character = protagonist_name if player_nickname and protagonist_name else None
            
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
                "selected_character": selected_character,
                "is_my_content": req.is_my_content,
                "scene_status": SceneStatus.PROCESSING.value,
                "current_scene": {},
                "layer2_state": {
                    "choices_history": [],
                    "turn_count": 0,
                    "session_started_at": now,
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

            # 분할 스트리밍 생성 (_generate_split_ai 재사용)
            ctx = {
                "session_ref": self._session_ref(session_id),
                "session_data": session_doc,
                "content_id": content_id,
                "pub_data": pub_data,
                "priv_data": priv_data,
                "layer2": session_doc["layer2_state"],
                "choice_text": None,
                "is_free_play": False,
            }
            
            result_out: dict = {}
            async for sse_packet in self._generate_split_ai(ctx, session_id, result_out):
                yield sse_packet

            # 후처리
            yield f"data: {_json.dumps({'type': 'post_processing'})}\n\n"
            
            scene_data = result_out["scene_data"]
            scene_data = self._build_display_scene_sp(
                scene_data, {}, characters, char_states, player_nickname, game_language,
            )
            
            self._session_ref(session_id).update({
                "current_scene": scene_data,
                "scene_status": SceneStatus.READY.value,
                "updated_at": _now(),
            })

            # 플레이 통계 업데이트
            self._update_play_stats(uid, content_id, is_new_session=True)

            yield f"data: {_json.dumps({'type': 'complete', 'status': 'success', 'data': {'session_id': session_id, 'first_scene': scene_data}})}\n\n"
            
        except Exception as e:
            logger.error(f"Start game stream error: {e}")
            yield f"data: {_json.dumps({'type': 'error', 'message': str(e)})}\n\n"

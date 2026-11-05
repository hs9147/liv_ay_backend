"""
멀티플레이 파티 서비스
- Room(인스턴스) 생성/입장
- Party 생성/관리 (합류·탈퇴·방출·개인행동)
- 캐릭터 선택
- 게임 시작 및 장면 생성
- 투표(방출·합류) 처리
- Sync/Async 행동 제출
"""
import asyncio
import uuid
import random
import re
import string
import logging
from datetime import datetime, timezone
from typing import Optional

from google.cloud import firestore
from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.models.party import (
    MultiInstance, Party, PartyMember, PartyVote, RoomPlayer, TimerState,
    MemberStatus, VoteType, VoteStatus, VoteResponse, InstanceStatus,
    RoomCreateRequest, CharacterSelectRequest, ActionSubmitRequest,
)
from app.domains.content.services.content_helpers import load_content
from app.core.config import get_settings
from app.core.errors import AppError, AppPermissionError
from app.core.internal_auth import call_internal_quietly
from app.models.game import SceneStatus
from app.shared.report_service import (
    assert_not_banned, assert_not_banned_data, record_safety_ban,
)
from app.shared.monitor_service import MonitorService
from app.shared.multi_display_scene import register_multi_background_updater
from app.shared.background_image_pool import BackgroundImagePoolService
from app.models.monitor import RequestType
from app.domains.game.services.story_manager import StoryManager
from app.shared.vertex_ai_service import ContentSafetyError
from app.domains.content.services.content_service import _download_context_cached
from app.domains.game.services.game_service import (
    _select_josa, _normalize_josa, _DEFAULT_ADDRESS_TERM, _weighted_npc_choice, _dlg_entries_to_str,
    _rating_eligible, TEXT_COIN_COST, CUSTOM_TEXT_COIN_COST, FREE_PLAY_COIN_COST,
    _merge_char_link_state, _update_char_goals_impl, _SAFETY_WARNING, PhaseTimer,
    rag_fields,
)
from app.utils.state_utils import collect_stage_summaries

_RATING_MIN_TURNS = 10  # 멀티 종료/퇴장 시 별점 요청 최소 진행 턴 (싱글 종료와 동일)

logger = logging.getLogger(__name__)

# 백그라운드 배경 생성 태스크 참조 보관 (GC로 중단되지 않도록)
_BG_TASKS: set = set()

_COLLECTION = "multiInstances"




_CHAT_COLLECTION = "instanceChats"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _generate_room_code() -> str:
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=6))


_CHAR_ID_RE = re.compile(
    r"\{?(char_[a-zA-Z0-9_]+|temp_\w+_[A-Z])(은|는|이|가|을|를|과|와|의|아|야|으로|로)?\}?"
)


def _npc_static_label(char: dict, game_language: str = "ko") -> str:
    """NPC 표시 이름: 실명(static.name) 우선, 없으면 그/그녀."""
    static = char.get("static") or {}
    default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])
    name_i18n = static.get("name_i18n") or {}
    name = name_i18n.get(game_language) or static.get("name")
    return name or (
        default_terms["female"] if static.get("gender") == "female" else default_terms["male"]
    )


def _npc_honorific_label(char: dict, char_states: dict, viewer_id: str | None, game_language: str = "ko") -> str:
    """NPC 호칭 라벨: 호칭 → 실명 → 대명사."""
    static = char.get("static") or {}
    cid = char.get("character_id", "")
    default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])
    if viewer_id:
        rel = char_states.get(viewer_id, {}).get("relationships", {}).get(cid, {})
        honorific = (rel.get("호칭") or "").strip()
        if honorific:
            return honorific
    name_i18n = static.get("name_i18n") or {}
    name = name_i18n.get(game_language) or static.get("name")
    return name or (
        default_terms["female"] if static.get("gender") == "female" else default_terms["male"]
    )


def _send_scene_push(
    db: Client, instance_id: str, party: "Party", content_title: str,
    exclude_uid: str | None = None,
    body: str = "새로운 장면이 도착했습니다.",
    notif_type: str = "scene_update",
    coin_balances: dict[str, int] | None = None,
):
    """파티 멤버에게 장면 업데이트 FCM 푸시 알림 전송 + 알림 이력 저장.
    coin_balances가 있으면 해당 멤버의 알림에 환불/차감 후 잔액을 실어, 씬 생성 실패로
    display_scene이 갱신되지 않는 경우에도 클라이언트가 잔액을 맞출 수 있게 한다."""
    uids = [
        uid for uid, m in party.members.items()
        if m.status in (MemberStatus.ACTIVE, MemberStatus.SOLO) and uid != exclude_uid
    ]
    if not uids:
        return

    now = _now()
    noti_ref = db.collection("multiInstances").document(instance_id).collection("notifications")
    batch = db.batch()
    for uid in uids:
        batch.set(noti_ref.document(), {
            "uid": uid,
            "type": notif_type,
            "title": content_title,
            "body": body,
            "read": False,
            "created_at": now,
            "coin_balance": (coin_balances or {}).get(uid),
        })
    batch.commit()

    user_docs = db.get_all([db.collection("users").document(uid) for uid in uids])
    tokens = []
    for doc in user_docs:
        if doc.exists:
            data = doc.to_dict() or {}
            if not data.get("notifications_enabled", False):
                continue
            token = data.get("fcm_token")
            if token:
                tokens.append(token)
    if not tokens:
        return
    try:
        from firebase_admin import messaging
        notification = messaging.Notification(
            title=content_title,
            body=body,
        )
        messages = [
            messaging.Message(notification=notification, token=token, data={"type": "scene_update"})
            for token in tokens
        ]
        messaging.send_each(messages)
    except Exception as e:
        logger.warning(f"FCM push failed: {e}")


def _build_display_labels_mp(
    scene_data: dict, characters: list[dict], char_states: dict, id_to_nickname: dict[str, str], game_language: str = "ko",
) -> dict[str, str]:
    """멀티플레이용 character_id → 표시 이름 매핑.
    플레이어 캐릭터는 닉네임(공개 설정 시 "닉네임(캐릭터이름)"), NPC는 실명 우선, temp 캐릭터는 역할."""
    char_map = {c.get("character_id"): c for c in characters}
    default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])
    labels: dict[str, str] = {}

    def _resolve(cid: str, temp_role: dict | None = None) -> str:
        if cid in id_to_nickname:
            return id_to_nickname[cid]
        if temp_role:
            return temp_role.get("name") or temp_role.get("role_hint") or (
                default_terms["female"] if temp_role.get("gender") == "female" else default_terms["male"]
            )
        char = char_map.get(cid)
        if char:
            return _npc_static_label(char, game_language)
        if cid.startswith("temp_"):
            from app.domains.game.services.game_service import _label_from_temp_id
            return _label_from_temp_id(cid, game_language)
        return cid

    for char_on_scene in scene_data.get("characters_on_scene", []):
        cid = char_on_scene.get("character_id", "")
        if not cid or cid in labels:
            continue
        labels[cid] = _resolve(cid, char_on_scene.get("temp_role"))

    # dialogue/choices 발화자 중 characters_on_scene에 없는 항목 보완
    for e in scene_data.get("dialogue") or []:
        cid = e.get("character_id", "")
        if cid and cid not in labels:
            labels[cid] = _resolve(cid)
    for c in scene_data.get("choices") or []:
        cid = c.get("character_id", "")
        if cid and cid not in labels:
            labels[cid] = _resolve(cid)

    for cid, nickname in id_to_nickname.items():
        labels.setdefault(cid, nickname)
    return labels


def _build_honorific_labels_mp(
    scene_data: dict, characters: list[dict], char_states: dict, id_to_nickname: dict[str, str], game_language: str = "ko",
    viewer_id: str | None = None,
) -> dict[str, str]:
    """멀티플레이 dialogue/choice용 호칭 라벨: 플레이어는 닉네임(공개 설정 시 "닉네임(캐릭터이름)"), NPC 호칭→실명→대명사.
    viewer_id가 주어지면 그 화자 시점의 NPC 관계 호칭을 사용한다."""
    char_map = {c.get("character_id"): c for c in characters}
    default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])
    if viewer_id is None:
        viewer_id = next(iter(id_to_nickname), None)
    labels: dict[str, str] = {}

    def _resolve(cid: str, temp_role: dict | None = None) -> str:
        # 플레이어는 닉네임(공개 설정 시 "닉네임(캐릭터이름)")으로 표기 (실명/호칭 사용 안 함)
        if cid in id_to_nickname:
            return id_to_nickname[cid]
        # NPC: 화자(viewer) 시점 관계 호칭 우선
        if viewer_id and viewer_id != cid:
            honorific = (
                char_states.get(viewer_id, {}).get("relationships", {}).get(cid, {}).get("호칭") or ""
            ).strip()
            if honorific:
                return honorific
        if temp_role:
            return temp_role.get("title") or temp_role.get("name") or temp_role.get("role_hint") or (
                default_terms["female"] if temp_role.get("gender") == "female" else default_terms["male"]
            )
        char = char_map.get(cid)
        if char:
            return _npc_honorific_label(char, char_states, None, game_language)
        if cid.startswith("temp_"):
            from app.domains.game.services.game_service import _label_from_temp_id
            return _label_from_temp_id(cid, game_language)
        return cid

    for char_on_scene in scene_data.get("characters_on_scene", []):
        cid = char_on_scene.get("character_id", "")
        if not cid or cid in labels:
            continue
        labels[cid] = _resolve(cid, char_on_scene.get("temp_role"))

    for e in scene_data.get("dialogue") or []:
        cid = e.get("character_id", "")
        if cid and cid not in labels:
            labels[cid] = _resolve(cid)

    for cid, nickname in id_to_nickname.items():
        labels.setdefault(cid, nickname)
    return labels


def _apply_display_labels(
    text: str, labels: dict[str, str], char_map: dict[str, dict], char_states: dict, viewer_id: Optional[str], game_language: str = "ko",
) -> str:
    """텍스트 내 character_id를 표시 이름(닉네임/호칭/역할 등)으로 치환."""
    if not text:
        return text

    default_terms = _DEFAULT_ADDRESS_TERM.get(game_language, _DEFAULT_ADDRESS_TERM["ko"])

    def _replace(match: re.Match) -> str:
        cid = match.group(1)
        particle = match.group(2) or ""
        label = labels.get(cid)
        if not label:
            char = char_map.get(cid)
            if char:
                label = _npc_static_label(char, game_language)
        if not label and cid.startswith("temp_"):
            from app.domains.game.services.game_service import _label_from_temp_id
            label = _label_from_temp_id(cid, game_language)
        label = label or default_terms["male"]
        return label + _select_josa(label, particle)

    return _normalize_josa(_CHAR_ID_RE.sub(_replace, text))


def _build_display_scene(
    scene_data: dict, characters: list[dict], char_states: dict, id_to_nickname: dict[str, str], game_language: str = "ko",
    viewer_id: str | None = None,
) -> dict:
    """character_id를 표시 이름으로 치환한 씬 (current_scene과 별도 저장).
    - situation/outcome: 플레이어=닉네임, NPC=실명
    - dialogue 발화 내용 / 플레이어 선택지: 플레이어=닉네임, NPC=주체(화자/선택자) 시점 호칭
    - dialogue 화자 이름 / NPC 행동 선택지 주체: 플레이어=닉네임, NPC=실명
    시점 호칭이 없을 때 폴백: 주체 관계 호칭 없음 → NPC 실명 → 그/그녀(대명사),
    temp 캐릭터는 role_hint → canonical_id hint → 대명사."""
    labels_static = _build_display_labels_mp(scene_data, characters, char_states, id_to_nickname, game_language)
    char_map = {c.get("character_id"): c for c in characters}
    if viewer_id is None:
        viewer_id = next(iter(id_to_nickname), None)

    # 화자/선택자 시점별 호칭 라벨 캐시 — dialogue·choices에서 공유해 동일 시점 재계산을 피한다.
    _viewer_labels: dict[str | None, dict] = {}

    def _labels_for(v: str | None) -> dict:
        if v not in _viewer_labels:
            _viewer_labels[v] = _build_honorific_labels_mp(
                scene_data, characters, char_states, id_to_nickname, game_language, viewer_id=v,
            )
        return _viewer_labels[v]

    display = dict(scene_data)
    display.pop("_pool_ctx", None)
    for field in ("situation", "outcome_description"):
        if display.get(field):
            display[field] = _apply_display_labels(display[field], labels_static, char_map, char_states, viewer_id, game_language)
    if isinstance(display.get("dialogue"), list):
        _dlg_entries = []
        for e in display["dialogue"]:
            # 화자별 호칭 적용: 화자 시점의 관계 호칭으로 speech/action 내 NPC를 치환
            # (플레이어는 닉네임(공개 설정 시 "닉네임(캐릭터이름)"), NPC는 화자 시점 호칭)
            speaker_id = e.get("character_id") or viewer_id
            spk_labels = _labels_for(speaker_id)
            _dlg_entries.append({
                **e,
                "speech": _apply_display_labels(e.get("speech", ""), spk_labels, char_map, char_states, speaker_id, game_language),
                "action": _apply_display_labels(e.get("action", ""), spk_labels, char_map, char_states, speaker_id, game_language),
            })
        # 화자 이름 라벨은 실명(플레이어 닉네임/NPC 실명) 사용 — 시점 호칭 아님
        display["dialogue"] = _dlg_entries_to_str(_dlg_entries, labels_static)
    player_char_ids = set(id_to_nickname.keys())
    # 코인 비용은 프론트가 자체 상수로 표시한다. 어뷰징 방지를 위해 백엔드 응답에 비용을 싣지 않는다.
    if display.get("choices"):
        # 선택지 주체(플레이어) 시점으로 NPC 호칭 적용 (viewer별 라벨 맵 캐시)
        new_choices = []
        for c in display["choices"]:
            cid = c.get("character_id")
            is_npc_choice = bool(cid) and cid not in player_char_ids
            # 플레이어 선택지는 그 플레이어 시점, NPC 행동 선택지는 기본(첫 플레이어) 시점
            choice_viewer = viewer_id if is_npc_choice else (cid or viewer_id)
            applied = _apply_display_labels(
                c.get("text", ""), _labels_for(choice_viewer), char_map, char_states, choice_viewer, game_language,
            )
            if is_npc_choice:
                # NPC 행동 선택지 주체(앞 접두 이름)는 실명 표기
                applied = f"{labels_static.get(cid, cid)}: {applied}"
            new_choices.append({**c, "text": applied})
        display["choices"] = new_choices
    return display


def _filter_choices_for_player(result: dict, my_cid: str | None) -> dict:
    """응답 내 choices/display_scene.choices를 본인 캐릭터만 남긴다."""
    if not my_cid or not isinstance(result, dict):
        return result
    for key in (None, "display_scene"):
        target = result.get(key) if key else result
        if isinstance(target, dict) and isinstance(target.get("choices"), list):
            target["choices"] = [
                c for c in target["choices"]
                if not c.get("character_id") or c["character_id"] == my_cid
            ]
    return result


def _resolve_choice_text(req: "ActionSubmitRequest", current_scene: dict | None) -> str | None:
    if req.custom_text is not None:
        return req.custom_text
    if req.choice_id is not None and current_scene:
        for c in current_scene.get("choices", []):
            if c.get("id") == req.choice_id:
                return c.get("text")
    return None


def _merge_known_characters(
    existing: list[dict] | None, scene_data: dict,
    characters: list[dict], player_char_ids: set[str],
    game_language: str = "ko",
) -> list[dict]:
    """씬 등장 NPC/단역을 기존 known 목록에 누적(character_id 기준 중복 제거).
    player 캐릭터는 제외. 콘텐츠 캐릭터는 실명을 쓴다.
    단역(temp_*)은 실명(temp_role.name)이 있는 '유효 단역'만 등록하고, 같은 실명은
    한 번만 등록한다(canonical_id 드리프트로 한 인물이 여러 이름으로 보이는 현상 방지).
    익명 군중(name 없음)은 본문에만 표시되고 연락처에는 누적하지 않는다."""
    name_by_id = {}
    for c in characters:
        cid = c.get("character_id", "")
        if cid:
            static = c.get("static") or {}
            name_i18n = static.get("name_i18n") or {}
            name_by_id[cid] = name_i18n.get(game_language) or static.get("name", "")
    known: dict[str, dict] = {
        k["character_id"]: k for k in (existing or []) if k.get("character_id")
    }
    seen_names = {k.get("name", "") for k in known.values() if k.get("name")}
    for ch in scene_data.get("characters_on_scene", []):
        cid = ch.get("character_id", "")
        if not cid or cid in player_char_ids or cid in known:
            continue
        if cid.startswith("temp_"):
            name = ((ch.get("temp_role") or {}).get("name") or "").strip()
            if not name or name in seen_names:
                continue
        else:
            name = name_by_id.get(cid, "")
        if name:
            known[cid] = {"character_id": cid, "name": name}
            seen_names.add(name)
    return list(known.values())


_REF_TOKEN_RE = re.compile(r"\{(?:(npc|nick):)?([^}]+)\}")


def _resolve_ref_tokens(
    text: str | None, room: "MultiInstance", party: "Party",
) -> str | None:
    """직접 입력 텍스트 내 {npc:이름}, {nick:닉네임}, {이름} 토큰을 character_id로 치환.
    npc → known_characters에서 검색, nick → 파티원 닉네임에서 검색, 태그 없으면 전체 검색."""
    if not text:
        return text
    npc_map: dict[str, str] = {}
    for kc in (party.known_characters or []):
        cid = kc.get("character_id", "")
        name = kc.get("name", "")
        if cid and name:
            npc_map.setdefault(name, cid)

    nick_map: dict[str, str] = {}
    for uid, m in party.members.items():
        if not m.character_id:
            continue
        player = room.room_players.get(uid)
        if player and player.nickname:
            nick_map.setdefault(player.nickname, m.character_id)

    def _replace(match: re.Match) -> str:
        tag, name = match.group(1), match.group(2)
        # 해결 실패 시 중괄호를 남기지 않고 이름만 반환 (표시 텍스트에 { } 누출 방지)
        if tag == "npc":
            return npc_map.get(name, name)
        if tag == "nick":
            return nick_map.get(name, name)
        return npc_map.get(name) or nick_map.get(name) or name

    return _REF_TOKEN_RE.sub(_replace, text)


def _init_party_state(world_state: dict) -> dict:
    return {
        "active_event_ids": list(world_state.get("active_event_ids", [])),
        "possible_event_ids": list(world_state.get("possible_event_ids", [])),
        "current_time": dict(world_state.get("current_time", {})),
        "current_site": dict(world_state.get("current_site", {})),
    }


def _build_actor_layer2(layer2_state: dict, actor_id: str) -> dict:
    """individual_activity_allowed 환경에서 actor 전용 world_state를 포함한 layer2 반환."""
    party_states = layer2_state.get("party_states", {})
    actor_state = party_states.get(actor_id)
    if actor_state is None:
        return layer2_state
    import copy
    actor_layer2 = copy.copy(layer2_state)
    base_world = dict(layer2_state.get("world_state", {}))
    base_world["active_event_ids"] = list(actor_state.get("active_event_ids", []))
    base_world["possible_event_ids"] = list(actor_state.get("possible_event_ids", []))
    base_world["current_time"] = dict(actor_state.get("current_time", {}))
    base_world["current_site"] = dict(actor_state.get("current_site", {}))
    actor_layer2["world_state"] = base_world
    actor_layer2["choices_history"] = [
        entry for entry in layer2_state.get("choices_history", []) if entry["actor_id"] == actor_id
    ]
    return actor_layer2


def _load_layer2(db, instance_id: str, room: "MultiInstance") -> dict:
    layer2 = room.layer2_state if isinstance(room.layer2_state, dict) else {}
    if not layer2:
        layer2 = {
            "turn_count": 0,
            "char_states": {}, "world_state": {},
            "consecutive": {"last_type": None, "count": 0, "risk_modifier": 1.0, "change_modifier": 1.0},
        }
    # choices_history는 turn_history 서브컬렉션에 저장되므로 별도로 로드해 병합한다.
    layer2["choices_history"] = _load_history(db, instance_id)
    return layer2


async def _fetch_scene_chunks(rag_service, content_id: str, layer2_state: dict) -> list[dict]:
    world_state = layer2_state.get("world_state", {})
    active_ids = world_state.get("active_event_ids", [])
    events_state = world_state.get("events", {})
    return await rag_service.fetch_scene_chunks(
        content_id=content_id,
        event_ids=active_ids,
        event_states=events_state,
    )


def _resolve_scene_text(scene_chunks: list[dict], context_text: str) -> None:
    if not context_text:
        return
    for chunk in scene_chunks:
        off, sz = chunk.get("offset", 0), chunk.get("size", 0)
        if sz > 0:
            chunk["text"] = context_text[off:off + sz]


async def _fetch_free_play_chunks(content_id: str, layer2_state: dict, choice_text: str | None, priv_data: dict) -> list[dict]:
    query_parts = [choice_text] if choice_text else []
    history = layer2_state.get("choices_history", [])
    if history:
        prev = history[-1]
        if prev.get("outcome_description"):
            query_parts.append(prev["outcome_description"])
        dlg = prev.get("dialogue") or []
        if dlg:
            query_parts.append(" ".join(d.get("speech", "") for d in dlg[:3]))
    query = " ".join(query_parts)[:500]
    if not query.strip():
        return []
    from app.shared.embedding_service import search_similar_scenes
    similar = await search_similar_scenes(content_id, query, top_k=3)
    # 임베딩은 scene_id만 찾는 데 사용하고, 본문은 최신 전체 컨텍스트를 scene의 offset/size로 슬라이스해 가져온다.
    scenes_by_id = {s.get("scene_id"): s for s in priv_data.get("scenes", [])}
    context_text = priv_data.get("context", "")
    result = []
    for s in similar:
        sid = s.get("scene_id", "")
        scene_meta = scenes_by_id.get(sid)
        if not scene_meta:
            continue
        off, sz = scene_meta.get("offset", 0), scene_meta.get("size", 0)
        text = context_text[off:off + sz] if sz > 0 else ""
        result.append({"scene_id": sid, "event_id": scene_meta.get("event_id"), "text": text, "role": "reference"})
    return result



def _is_custom_action(req: "ActionSubmitRequest") -> bool:
    """커스텀 입력인지. _resolve_choice_text가 어느 분기를 타는지와 같은 기준이라
    과금 단가와 실제 사용된 텍스트가 항상 일치한다."""
    return req.custom_text is not None


def _charge_coin(db, uid: str, is_custom: bool, content_id: str, free_play: bool = False) -> tuple[int, bool, int]:
    """행동 코인 차감. (차감액, 커스텀여부, 차감 후 잔액) 반환 — 실패 시 환불에 사용.

    is_custom은 호출부가 요청에서 직접 판정해 넘긴다. 예전에는 choice_text가
    "["로 시작하는지로 추론했는데, 선택지를 골라도 _resolve_choice_text가 선택지
    본문을 그대로 돌려주므로 전부 커스텀으로 판정돼 3코인짜리 선택지가 10코인으로
    청구됐다. "["로 시작하는 합성 힌트는 uid가 비어 있어 애초에 과금 대상이 아니다."""
    from app.shared.credit_engine import CreditEngine
    from app.models.transaction import TransactionType
    credit = CreditEngine(db)
    if is_custom:
        coin_cost = CUSTOM_TEXT_COIN_COST
    elif free_play:
        coin_cost = FREE_PLAY_COIN_COST
    else:
        coin_cost = TEXT_COIN_COST
    try:
        tx = credit.apply_coin(
            uid=uid, amount=-coin_cost,
            tx_type=TransactionType.CUSTOM_TEXT if is_custom else TransactionType.TEXT,
            content_id=content_id,
        )
    except AppError:
        # AppError는 ValueError의 하위 클래스다. except ValueError로 뭉뚱그리면
        # apply_coin이 던진 USER_NOT_FOUND까지 INSUFFICIENT_COIN_BALANCE로
        # 바뀌어 계정 문제가 "코인이 부족합니다"로 안내된다. 코드는 그대로 전파한다.
        raise
    except ValueError:
        raise AppError("INSUFFICIENT_COIN_BALANCE")
    return coin_cost, is_custom, tx["balance_after"]


def _charge_party_members(db, members_actions: list, content_id: str, free_play: bool = False) -> dict[str, dict]:
    """동기 턴 씬 생성 직전에 파티 멤버 전원의 행동 코인을 차감하고
    {uid: {"amount", "is_custom", "balance"}} 차감 기록을 반환한다.
    한 명이라도 실패하면 이미 차감된 멤버를 되돌린 뒤 예외를 전파한다."""
    charges: dict[str, dict] = {}
    for ma in members_actions:
        muid = ma.get("uid")
        if not muid:  # 세계 변화 힌트 등 합성 항목(uid="")은 제외
            continue
        try:
            # is_custom이 없는 항목은 이 수정 이전에 큐에 쌓인 것이다. 선택지
            # 단가로 처리한다 — 과다청구보다 과소청구가 안전한 쪽이다.
            amount, is_custom, balance = _charge_coin(
                db, muid, bool(ma.get("is_custom")), content_id, free_play=free_play,
            )
        except Exception:
            # AppError만 잡으면 Firestore 오류(DeadlineExceeded 등)가 그대로
            # 빠져나가 앞서 차감된 멤버가 환불되지 않는다 — 코인 유실이다.
            # 차감 실패 원인과 무관하게 되돌린 뒤 전파한다.
            _refund_party_members(db, charges, content_id)
            raise
        charges[muid] = {"amount": amount, "is_custom": is_custom, "balance": balance}
    return charges


def _refund_coin(db, uid: str, amount: int, is_custom: bool, content_id: str) -> int | None:
    """씬 생성 실패 시 차감된 행동 코인을 환불하고 환불 후 잔액을 반환한다(실패 시 None)."""
    if amount <= 0:
        return None
    from app.shared.credit_engine import CreditEngine
    from app.models.transaction import TransactionType
    try:
        tx = CreditEngine(db).apply_coin(
            uid=uid, amount=amount,
            tx_type=TransactionType.CUSTOM_TEXT_REFUND if is_custom else TransactionType.TEXT_REFUND,
            content_id=content_id,
        )
        return tx["balance_after"]
    except Exception:
        logger.error(f"Coin refund failed for uid={uid}, amount={amount}", exc_info=True)
        return None


def _record_play_turns(db, uids: list[str]) -> None:
    """씬 생성이 성공한 턴을 각 멤버의 플레이 미션 진행도에 누적한다 (best-effort)."""
    from app.shared.credit_engine import CreditEngine
    credit = CreditEngine(db)
    for uid in uids:
        if uid:
            credit.record_play_turn(uid, mode="multi")


def _coin_balance(db, uid: str) -> int | None:
    """현재 코인 잔액 조회 (차감 실패 등 tx가 없는 경로에서 클라이언트 동기화용)."""
    try:
        data = db.collection("users").document(uid).get().to_dict() or {}
        return data.get("credits", {}).get("coin", 0)
    except Exception:
        logger.error(f"Coin balance lookup failed for uid={uid}", exc_info=True)
        return None


def _refund_party_members(db, charges: dict[str, dict], content_id: str) -> dict[str, int]:
    """동기 턴 씬 생성 실패 시 _charge_party_members의 차감 기록대로 환불하고 {uid: 잔액}을 반환한다.
    (차감액을 기록에서 그대로 읽으므로 자유플레이 단가도 정확히 되돌아간다.)"""
    balances: dict[str, int] = {}
    for muid, charge in charges.items():
        balance = _refund_coin(db, muid, charge["amount"], charge["is_custom"], content_id)
        if balance is not None:
            balances[muid] = balance
    return balances


def _party_leader_uid(party) -> str | None:
    """파티 리더 = 가장 먼저 합류한 활성/솔로 멤버 (생성자). 리더 부재 시 None."""
    members = [
        m for m in party.members.values()
        if m.status in (MemberStatus.ACTIVE, MemberStatus.SOLO)
    ]
    if not members:
        return None
    return min(members, key=lambda m: (m.joined_at is None, m.joined_at)).uid


def _split_npc_actions(scene_data: dict, player_cid_set: set) -> None:
    """플레이어 character_id 이외의 choice를 NPC 행동으로 분리해 scene_data에 in-place 반영."""
    player_choices: list = []
    npc_by_char: dict[str, list] = {}
    for c in scene_data.get("choices", []):
        cid = c.get("character_id")
        if cid and cid not in player_cid_set:
            npc_by_char.setdefault(cid, []).append(c)
        else:
            player_choices.append(c)
    scene_data["npc_actions"] = [
        {"character_id": cid, "text": _weighted_npc_choice(cs).get("text", "")}
        for cid, cs in npc_by_char.items()
    ]
    scene_data["choices"] = player_choices


def _enqueue(room_ref, item: dict) -> None:
    from google.cloud.firestore import ArrayUnion
    room_ref.update({"turn_queue": ArrayUnion([item])})


# ── choices_history / display_scenes 서브컬렉션 ──────────────────
# 룸 문서(multiInstances/{id})는 자주 read/write/SSE로 통째로 오가므로,
# 턴마다 누적되는 대화 이력과 멤버별 표시용 씬은 서브컬렉션으로 분리해 문서 크기와
# 왕복 페이로드를 줄인다.

def _history_col(db, instance_id: str):
    return db.collection(_COLLECTION).document(instance_id).collection("turn_history")


def _load_history(db, instance_id: str, limit: int = 20) -> list[dict]:
    """최근 limit개 이력 항목을 서브컬렉션에서 시간순으로 로드.
    동기 모드는 한 turn에 파티 수만큼 항목이 동시에 쌓일 수 있어 turn만으로는
    정렬·구분이 안 되므로, 단일 정렬키 seq(=turn*1000+turn내순번)를 사용한다."""
    docs = (
        _history_col(db, instance_id)
        .order_by("seq", direction="DESCENDING")
        .limit(limit)
        .get()
    )
    entries = [d.to_dict() for d in docs]
    entries.reverse()
    return entries


def _save_turn_history(
    db, instance_id: str, *, actor_id: str, turn: int, scene: dict,
    choice_text: str | None, seq_index: int = 0,
) -> dict:
    """모든 멀티 모드의 이력 항목을 조립·저장하고 메모리에도 사용할 값을 반환한다."""
    entry = {
        "actor_id": actor_id, "turn": turn,
        "outcome_description": scene.get("outcome_description") or "",
        "dialogue": scene.get("dialogue") or [],
        "user_action": choice_text or "",
        "npc_actions": scene.get("npc_actions") or [],
    }
    seq = turn * 1000 + seq_index
    _history_col(db, instance_id).document(f"{seq:09d}_{entry['actor_id']}").set({**entry, "seq": seq})
    return entry


def _persistable_layer2(layer2_state: dict) -> dict:
    """choices_history는 turn_history 서브컬렉션에 별도 저장하므로 룸 문서에는 제외하고 저장한다."""
    return {k: v for k, v in layer2_state.items() if k != "choices_history"}


def _display_scene_col(db, instance_id: str):
    return db.collection(_COLLECTION).document(instance_id).collection("display_scenes")


def _set_display_scene_background(db, instance_id: str, uid: str, image_url: str) -> None:
    """장면 이미지가 생겼을 때 그 사람 화면의 배경을 갈아 끼운다.

    media가 부른다(포트 경유). 저장 위치를 아는 것은 여기뿐이다."""
    _display_scene_col(db, instance_id).document(uid).set(
        {"scene": {"background_image_url": image_url}}, merge=True,
    )


register_multi_background_updater(_set_display_scene_background)


def _commit_room_and_display_scenes(
    db, instance_id: str, room_update: dict | None,
    party_id: str, display_scenes: dict[str, dict] | None,
) -> None:
    """룸 문서 update와 멤버별 display_scene 저장을 하나의 배치로 묶어 왕복을 줄인다."""
    if not room_update and not display_scenes:
        return
    batch = db.batch()
    if room_update:
        batch.update(db.collection(_COLLECTION).document(instance_id), room_update)
    if display_scenes:
        col = _display_scene_col(db, instance_id)
        now = _now()
        for uid, scene in display_scenes.items():
            batch.set(col.document(uid), {"party_id": party_id, "scene": scene, "updated_at": now})
    batch.commit()


def _load_display_scene(db, instance_id: str, uid: str) -> dict | None:
    doc = _display_scene_col(db, instance_id).document(uid).get()
    if not doc.exists:
        return None
    return (doc.to_dict() or {}).get("scene")


@firestore.transactional
def _claim_sync_queue(transaction, room_ref, active_party_ids: set) -> list | None:
    """동기 턴 처리를 원자적으로 1회만 트리거. 모든 활성 파티가 큐에 적재됐으면
    큐를 비우고 그 스냅샷을 반환, 아직이면 None. (중복 트리거 레이스 방지)"""
    snap = room_ref.get(transaction=transaction)
    data = snap.to_dict() or {}
    queue = data.get("turn_queue") or []
    queued_ids = {item["actor_id"] for item in queue}
    if not active_party_ids.issubset(queued_ids):
        return None
    transaction.update(room_ref, {"turn_queue": []})
    return queue




class PartyService:
    def __init__(self, db: Client):
        self.db = db
        self.story_manager = StoryManager()
        self.monitor = MonitorService(db)

    # ── 내부 헬퍼 ─────────────────────────────────────────────

    def _commit_party_turn(
        self, instance_id: str, party_id: str, party: "Party",
        layer2_state: dict, scene: dict, choice_text: str | None, priv_data: dict,
        display_scenes: dict[str, dict] | None = None,
        uid: str | None = None,
    ) -> dict:
        turn = layer2_state.get("turn_count", 0) + 1
        history_entry = _save_turn_history(
            self.db, instance_id, actor_id=party_id, turn=turn, scene=scene, choice_text=choice_text,
        )
        history = layer2_state.get("choices_history", [])
        history.append(history_entry)
        layer2_state["turn_count"] = turn
        layer2_state["choices_history"] = history[-20:]
        vote_expiry_updates = self._compute_vote_expiry_updates(party, turn, party_id)
        now2 = _now()
        update_payload: dict = {
            "layer2_state": _persistable_layer2(layer2_state),
            f"parties.{party_id}.turn_count": turn,
            f"parties.{party_id}.consecutive_no_response": 0,
            f"parties.{party_id}.timer_state": {
                "is_paused": False, "turn_started_at": now2,
                "elapsed_before_pause": 0.0, "paused_at": None,
            },
            "updated_at": now2,
            **vote_expiry_updates,
        }
        for member_uid in party.members:
            update_payload[f"parties.{party_id}.members.{member_uid}.action_submitted"] = False
            update_payload[f"parties.{party_id}.members.{member_uid}.submitted_action"] = None
        self._room_ref(instance_id).update(update_payload)
        my_display = (display_scenes or {}).get(uid) if uid else None
        return {**scene, "display_scene": my_display or scene, "turn_count": turn, "waiting": False}

    def _room_ref(self, instance_id: str):
        return self.db.collection(_COLLECTION).document(instance_id)

    def _get_room(self, instance_id: str) -> MultiInstance:
        doc = self._room_ref(instance_id).get()
        if not doc.exists:
            raise AppError("ROOM_NOT_FOUND")
        return MultiInstance.model_validate(doc.to_dict())

    def _nickname_for(self, uid: str) -> str:
        user_doc = self.db.collection("users").document(uid).get()
        if user_doc.exists:
            return user_doc.to_dict().get("nickname", uid[:8])
        return uid[:8]

    def _id_to_nickname_map(self, room: "MultiInstance", viewer_uid: str | None = None) -> dict[str, str]:
        """character_id → 플레이어 표시 라벨 매핑 (viewer_uid 시점).
        character_selection_public(닉네임 공개)이면 "캐릭터이름(닉네임)".
        비공개면 본인(viewer_uid)에게는 "캐릭터이름(닉네임)", 다른 사람에게는 캐릭터 이름만 표시."""
        mapping: dict[str, str] = {}
        for party in room.parties.values():
            for player_uid, member in party.members.items():
                if member.character_id:
                    player = room.room_players.get(player_uid)
                    if player:
                        if room.character_selection_public or player_uid == viewer_uid:
                            label = player.nickname
                            if member.character_name:
                                label = f"{member.character_name}({label})"
                        else:
                            label = member.character_name or player.nickname
                        mapping[member.character_id] = label
        return mapping

    # ── Room CRUD ─────────────────────────────────────────────

    def create_room(self, uid: str, req: RoomCreateRequest) -> dict:
        assert_not_banned(self.db, uid)
        pub_data, _ = load_content(self.db, req.content_id)

        content_max = pub_data.get("max_players", 1)
        max_players = min(req.max_players, content_max)
        party_size_limit = min(req.party_size_limit, 5, content_max)

        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        game_language = user_data.get("game_language") or "ko"

        # room_code 중복 방지
        for _ in range(10):
            code = _generate_room_code()
            if not self.db.collection(_COLLECTION).where(filter=FieldFilter("room_code", "==", code)).limit(1).get():
                break

        instance_id = str(uuid.uuid4())
        party_id = str(uuid.uuid4())[:8]
        now = _now()
        nickname = self._nickname_for(uid)

        room_data = {
            "instance_id": instance_id,
            "room_code": code,
            "room_name": (req.room_name or "")[:30],
            "content_id": req.content_id,
            "host_uid": uid,
            "game_language": game_language,
            "status": InstanceStatus.WAITING.value,
            "is_public": req.is_public,
            "game_mode": req.game_mode,
            "image_style": req.image_style,
            "turn_time_limit": req.turn_time_limit,
            "timeout_change": req.timeout_change,
            "max_players": max_players,
            "party_size_limit": party_size_limit,
            "allow_late_join": req.allow_late_join,
            "allow_party_change": req.allow_party_change,
            "character_selection": req.character_selection,
            "character_selection_public": req.character_selection_public,
            "individual_activity_allowed": req.individual_activity_allowed,
            "temp_solo_allowed": req.temp_solo_allowed,
            "conflict_resolution": req.conflict_resolution,
            "turn_queue": [],
            "layer2_state": {},
            "player_uids": [uid],
            "room_players": {
                uid: {
                    "uid": uid,
                    "nickname": nickname,
                    "party_id": party_id,
                    "joined_at": now,
                }
            },
            "parties": {
                party_id: {
                    "party_id": party_id,
                    "status": "active",
                    "turn_count": 0,
                    "consecutive_no_response": 0,
                    "current_scene": None,
                    "timer_state": {
                        "is_paused": False,
                        "turn_started_at": None,
                        "elapsed_before_pause": 0.0,
                        "paused_at": None,
                    },
                    "members": {
                        uid: {
                            "uid": uid,
                            "character_id": None,
                            "status": MemberStatus.ACTIVE.value,
                            "action_submitted": False,
                            "submitted_action": None,
                            "joined_at": now,
                        }
                    },
                    "active_votes": {},
                }
            },
            "created_at": now,
            "updated_at": now,
        }
        self._room_ref(instance_id).set(room_data)
        return {"instance_id": instance_id, "room_code": code, "party_id": party_id}

    def get_room(self, instance_id: str) -> dict:
        doc = self._room_ref(instance_id).get()
        if not doc.exists:
            raise AppError("ROOM_NOT_FOUND")
        return doc.to_dict()

    def get_rooms_by_content(self, content_id: str) -> list[dict]:
        docs = (
            self.db.collection(_COLLECTION)
            .where(filter=FieldFilter("content_id", "==", content_id))
            .where(filter=FieldFilter("status", "==", InstanceStatus.WAITING.value))
            .order_by("created_at", direction="DESCENDING")
            .limit(20)
            .get()
        )
        # 비공개 방은 목록에서 제외 (레거시 방은 필드 부재 시 공개로 간주)
        return [r for r in (d.to_dict() for d in docs) if r.get("is_public", True)]

    def _join_room(self, uid: str, instance_id: str) -> dict:
        from google.cloud.firestore import ArrayUnion
        room = self._get_room(instance_id)
        if uid in room.room_players:
            return {"instance_id": instance_id}

        total = len(room.room_players)
        if total >= room.max_players:
            raise AppError("ROOM_FULL")
        if room.status == InstanceStatus.WAITING:
            pass
        elif room.status == InstanceStatus.ACTIVE and room.allow_late_join:
            pass
        else:
            raise AppError("ROOM_NOT_ACCEPTING_PLAYERS")

        nickname = self._nickname_for(uid)
        now = _now()
        self._room_ref(instance_id).update({
            f"room_players.{uid}": {
                "uid": uid,
                "nickname": nickname,
                "party_id": None,
                "joined_at": now,
            },
            "player_uids": ArrayUnion([uid]),
            "updated_at": now,
        })
        return {"instance_id": instance_id}

    def join_room_by_code(self, uid: str, room_code: str) -> dict:
        assert_not_banned(self.db, uid)
        docs = (
            self.db.collection(_COLLECTION)
            .where(filter=FieldFilter("room_code", "==", room_code))
            .limit(1)
            .get()
        )
        if not docs:
            raise AppError("ROOM_NOT_FOUND")
        instance_id = docs[0].id
        return self._join_room(uid, instance_id)

    def join_room_by_id(self, uid: str, instance_id: str) -> dict:
        assert_not_banned(self.db, uid)
        return self._join_room(uid, instance_id)

    # ── Party 관리 ────────────────────────────────────────────

    def create_party(self, uid: str, instance_id: str) -> dict:
        room = self._get_room(instance_id)
        if uid not in room.room_players:
            raise AppPermissionError("NOT_IN_THIS_ROOM")
        player = room.room_players[uid]
        if player.party_id is not None:
            raise AppError("ALREADY_IN_A_PARTY")

        party_id = str(uuid.uuid4())[:8]
        now = _now()
        self._room_ref(instance_id).update({
            f"parties.{party_id}": {
                "party_id": party_id,
                "status": "active",
                "turn_count": 0,
                "consecutive_no_response": 0,
                "current_scene": None,
                "timer_state": {
                    "is_paused": False,
                    "turn_started_at": None,
                    "elapsed_before_pause": 0.0,
                    "paused_at": None,
                },
                "members": {
                    uid: {
                        "uid": uid,
                        "character_id": None,
                        "status": MemberStatus.ACTIVE.value,
                        "action_submitted": False,
                        "submitted_action": None,
                        "joined_at": now,
                    }
                },
                "active_votes": {},
            },
            f"room_players.{uid}.party_id": party_id,
            "updated_at": now,
        })
        return {"party_id": party_id}

    def rename_room(self, uid: str, instance_id: str, name: str) -> dict:
        room = self._get_room(instance_id)
        if room.host_uid != uid:
            raise AppPermissionError("HOST_ONLY_CAN_RENAME_ROOM")
        self._room_ref(instance_id).update({
            "room_name": name[:30],
            "updated_at": _now(),
        })
        return {"ok": True}

    def rename_party(self, uid: str, instance_id: str, party_id: str, name: str) -> dict:
        room = self._get_room(instance_id)
        if uid not in room.room_players:
            raise AppPermissionError("NOT_IN_THIS_ROOM")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if _party_leader_uid(party) != uid:
            raise AppPermissionError("PARTY_LEADER_ONLY_CAN_RENAME")
        self._room_ref(instance_id).update({
            f"parties.{party_id}.name": name,
            "updated_at": _now(),
        })
        return {"ok": True}

    def request_join_party(self, uid: str, instance_id: str, party_id: str) -> dict:
        """파티 합류 신청
        - 로비(대기 중)에서는 파티 선택/이동이 자유로워 투표 없이 즉시 합류한다.
        - 게임 진행 중에는 기존 파티원 과반수 동의(투표)가 필요하다.
        """
        room = self._get_room(instance_id)
        if uid not in room.room_players:
            raise AppPermissionError("NOT_IN_THIS_ROOM")
        if room.room_players[uid].party_id == party_id:
            raise AppError("ALREADY_IN_THIS_PARTY")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")

        party = room.parties[party_id]
        active_members = [
            m for m in party.members.values()
            if m.status in (MemberStatus.ACTIVE, MemberStatus.SOLO)
        ]
        if len(active_members) >= room.party_size_limit:
            raise AppError("PARTY_FULL")
        if not room.allow_party_change and room.status == InstanceStatus.ACTIVE:
            raise AppError("PARTY_CHANGE_NOT_ALLOWED_DURING_GAME")

        # 로비: 투표 없이 즉시 파티 이동/합류
        if room.status == InstanceStatus.WAITING:
            old_party_id = room.room_players[uid].party_id
            if old_party_id and old_party_id in room.parties:
                self._execute_leave_party(uid, instance_id, old_party_id)
            return self._execute_join_party(uid, instance_id, party_id)

        # 게임 진행 중 - 현재 파티원이 없으면 즉시 합류
        if not active_members:
            return self._execute_join_party(uid, instance_id, party_id)

        # 투표 발의
        vote_id = str(uuid.uuid4())[:8]
        responses: dict[str, str] = {uid: VoteResponse.AGREE.value}
        for m in active_members:
            responses[m.uid] = VoteResponse.PENDING.value

        current_turn = party.turn_count
        now = _now()
        self._room_ref(instance_id).update({
            f"parties.{party_id}.active_votes.{vote_id}": {
                "vote_id": vote_id,
                "type": VoteType.JOIN.value,
                "target_uid": uid,
                "proposer_uid": uid,
                "proposed_at_turn": current_turn,
                "responses": responses,
                "status": VoteStatus.PENDING.value,
            },
            "updated_at": now,
        })
        return {"vote_id": vote_id, "status": "pending"}

    def _execute_join_party(self, uid: str, instance_id: str, party_id: str) -> dict:
        now = _now()
        self._room_ref(instance_id).update({
            f"parties.{party_id}.members.{uid}": {
                "uid": uid,
                "character_id": None,
                "status": MemberStatus.ACTIVE.value,
                "action_submitted": False,
                "submitted_action": None,
                "joined_at": now,
            },
            f"room_players.{uid}.party_id": party_id,
            "updated_at": now,
        })
        return {"party_id": party_id, "status": "joined"}

    def leave_party(self, uid: str, instance_id: str, party_id: str) -> dict:
        room = self._get_room(instance_id)
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if uid not in party.members:
            raise AppError("NOT_IN_THIS_PARTY")

        is_host = uid == room.host_uid
        should_rate = self._multi_should_rate(room, uid)
        self._execute_leave_party(uid, instance_id, party_id)

        remaining = [u for u in room.player_uids if u != uid]
        if not remaining:
            self._delete_room(instance_id)
        elif is_host:
            ref = self._room_ref(instance_id)
            ref.update({
                "status": InstanceStatus.ENDED.value,
                "updated_at": _now(),
            })
            # SSE로 ENDED 상태를 받을 시간을 주기 위해 삭제를 잠깐 지연한다.
            # time.sleep은 이벤트 루프 전체를 멈추므로 별도 스레드 타이머로 대체.
            import threading
            threading.Timer(0.5, self._delete_room, args=(instance_id,)).start()
        return {"status": "left", "should_show_rating": should_rate}

    def _multi_should_rate(self, room: "MultiInstance", uid: str) -> bool:
        """멀티 종료/퇴장 시 별점 요청 여부 — 싱글과 동일 게이트(평가 활성+미평가) + 최소 진행 턴."""
        try:
            if uid not in room.room_players:
                return False
            party_id = room.room_players[uid].party_id
            turn = room.parties[party_id].turn_count if party_id and party_id in room.parties else 0
            if turn < _RATING_MIN_TURNS:
                return False
            pub_data, _ = load_content(self.db, room.content_id)
            return _rating_eligible(self.db, room.content_id, uid, pub_data)
        except Exception:
            return False

    def leave_room(self, uid: str, instance_id: str) -> dict:
        """방에서 완전히 나간다. 남은 참가자가 없으면 방을 삭제한다."""
        from google.cloud.firestore import ArrayRemove, DELETE_FIELD
        room = self._get_room(instance_id)
        if uid not in room.room_players:
            return {"status": "left", "should_show_rating": False}

        should_rate = self._multi_should_rate(room, uid)
        is_host = uid == room.host_uid
        party_id = room.room_players[uid].party_id
        update = {
            f"room_players.{uid}": DELETE_FIELD,
            "player_uids": ArrayRemove([uid]),
            "updated_at": _now(),
        }
        if party_id and party_id in room.parties:
            update[f"parties.{party_id}.members.{uid}.status"] = MemberStatus.LEFT.value
        self._room_ref(instance_id).update(update)

        remaining = [u for u in room.room_players if u != uid]
        if not remaining:
            self._delete_room(instance_id)
        elif is_host:
            ref = self._room_ref(instance_id)
            ref.update({
                "status": InstanceStatus.ENDED.value,
                "updated_at": _now(),
            })
            # SSE로 ENDED 상태를 받을 시간을 주기 위해 삭제를 잠깐 지연한다.
            # time.sleep은 이벤트 루프 전체를 멈추므로 별도 스레드 타이머로 대체.
            import threading
            threading.Timer(0.5, self._delete_room, args=(instance_id,)).start()
        return {"status": "left", "should_show_rating": should_rate}

    def end_game(self, uid: str, instance_id: str) -> dict:
        room = self._get_room(instance_id)
        if uid != room.host_uid:
            raise AppPermissionError("HOST_ONLY_CAN_END_GAME")
        should_rate = self._multi_should_rate(room, uid)
        self._delete_room(instance_id)
        return {"status": "deleted", "should_show_rating": should_rate}

    def _delete_room(self, instance_id: str) -> None:
        ref = self._room_ref(instance_id)
        bulk = self.db.bulk_writer()
        for msg_doc in ref.collection("messages").list_documents():
            bulk.delete(msg_doc)
        for noti_doc in ref.collection("notifications").list_documents():
            bulk.delete(noti_doc)
        for rs_doc in ref.collection("read_state").list_documents():
            bulk.delete(rs_doc)
        for hist_doc in ref.collection("turn_history").list_documents():
            bulk.delete(hist_doc)
        for ds_doc in ref.collection("display_scenes").list_documents():
            bulk.delete(ds_doc)
        bulk.delete(ref)
        bulk.close()

    def get_notifications(self, uid: str, instance_id: str) -> list[dict]:
        ref = self._room_ref(instance_id).collection("notifications")
        docs = (
            ref.where(filter=FieldFilter("uid", "==", uid))
            .order_by("created_at", direction="DESCENDING")
            .limit(50)
            .get()
        )
        result = []
        unread_refs = []
        for doc in docs:
            data = doc.to_dict()
            entry = {
                "id": doc.id,
                "type": data.get("type", ""),
                "title": data.get("title", ""),
                "body": data.get("body", ""),
                "read": data.get("read", False),
                "created_at": data["created_at"].isoformat() if data.get("created_at") else None,
            }
            result.append(entry)
            if not data.get("read", False):
                unread_refs.append(doc.reference)
        if unread_refs:
            batch = self.db.batch()
            for r in unread_refs:
                batch.update(r, {"read": True})
            batch.commit()
        return result

    def get_unread_counts(self, uid: str, instance_ids: list[str]) -> dict[str, int]:
        """이어하기 배지 수 = 미확인 알림 + 파티 채팅 + DM + 공유 미디어."""
        counts: dict[str, int] = {}
        for iid in instance_ids:
            room_ref = self._room_ref(iid)

            # 미확인 알림
            total = (
                room_ref.collection("notifications")
                .where(filter=FieldFilter("uid", "==", uid))
                .where(filter=FieldFilter("read", "==", False))
                .count()
                .get()[0][0]
                .value
            )

            room_doc = room_ref.get()
            if not room_doc.exists:
                counts[iid] = total
                continue

            room = room_doc.to_dict() or {}
            read_doc = room_ref.collection("read_state").document(uid).get()
            read_state = (read_doc.to_dict() or {}) if read_doc.exists else {}
            party_id = (room.get("room_players") or {}).get(uid, {}).get("party_id")

            # 내가 속한 파티의 미확인 채팅 + 공유 미디어
            # 마지막으로 읽은 시각 이후 항목만 조회해 매번 파티 채팅/미디어 전체를 훑지 않도록 한다.
            if party_id:
                read_party = read_state.get("party")
                party_msgs = room_ref.collection("messages").where(
                    filter=FieldFilter("party_id", "==", party_id)
                )
                if read_party is not None:
                    party_msgs = party_msgs.where(filter=FieldFilter("sent_at", ">", read_party))
                for d in party_msgs.get():
                    m = d.to_dict()
                    if m.get("type") == "party" and m.get("sender_uid") != uid:
                        total += 1

                read_media = read_state.get("media")
                media_query = room_ref.collection("party_media").where(
                    filter=FieldFilter("party_id", "==", party_id)
                )
                if read_media is not None:
                    media_query = media_query.where(filter=FieldFilter("shared_at", ">", read_media))
                for d in media_query.get():
                    m = d.to_dict()
                    if m.get("shared_by_uid") != uid:
                        total += 1

            # 나에게 온 미확인 DM
            read_dm = read_state.get("dm")
            dm_query = room_ref.collection("messages").where(
                filter=FieldFilter("target_uid", "==", uid)
            )
            if read_dm is not None:
                dm_query = dm_query.where(filter=FieldFilter("sent_at", ">", read_dm))
            for d in dm_query.get():
                m = d.to_dict()
                if m.get("type") == "dm":
                    total += 1

            counts[iid] = total
        return counts

    def _execute_leave_party(self, uid: str, instance_id: str, party_id: str) -> None:
        from google.cloud.firestore import ArrayRemove
        self._room_ref(instance_id).update({
            f"parties.{party_id}.members.{uid}.status": MemberStatus.LEFT.value,
            f"room_players.{uid}.party_id": None,
            "player_uids": ArrayRemove([uid]),
            "updated_at": _now(),
        })

    def kick_from_party(self, requester_uid: str, instance_id: str, party_id: str, target_uid: str) -> dict:
        """로비에서 호스트가 투표 없이 즉시 멤버를 파티에서 제외"""
        room = self._get_room(instance_id)
        if room.status != InstanceStatus.WAITING:
            raise AppError("KICK_LOBBY_ONLY")
        if requester_uid != room.host_uid:
            raise AppPermissionError("HOST_ONLY_CAN_REMOVE_MEMBERS")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if target_uid not in party.members:
            raise AppError("TARGET_NOT_IN_PARTY")

        self._execute_leave_party(target_uid, instance_id, party_id)
        return {"status": "kicked"}

    def toggle_solo(self, uid: str, instance_id: str, party_id: str) -> dict:
        room = self._get_room(instance_id)
        if not room.temp_solo_allowed:
            raise AppError("SOLO_ACTION_NOT_ALLOWED")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if uid not in party.members:
            raise AppError("NOT_IN_THIS_PARTY")

        member = party.members[uid]
        if member.status == MemberStatus.ACTIVE:
            new_status = MemberStatus.SOLO
        elif member.status == MemberStatus.SOLO:
            new_status = MemberStatus.ACTIVE
        else:
            raise AppError("CANNOT_TOGGLE_SOLO_STATUS")

        update_payload: dict = {
            f"parties.{party_id}.members.{uid}.status": new_status.value,
            "updated_at": _now(),
        }

        if room.individual_activity_allowed:
            layer2_state = room.layer2_state if isinstance(room.layer2_state, dict) else {}
            if new_status == MemberStatus.SOLO:
                # 파티 상태를 복사해 솔로 전용 actor_state 생성
                # 파티의 active 사건을 제외한 possible_events만 선정
                party_state = layer2_state.get("party_states", {}).get(party_id, {})
                party_active = set(party_state.get("active_event_ids", []))
                solo_possible = [
                    e for e in party_state.get("possible_event_ids", [])
                    if e not in party_active
                ]
                update_payload[f"layer2_state.party_states.{uid}"] = {
                    "active_event_ids": [],
                    "possible_event_ids": solo_possible,
                    "current_time": dict(party_state.get("current_time", {})),
                    "current_site": dict(party_state.get("current_site", {})),
                }
            else:
                # 솔로 복귀: 솔로 actor_state 삭제
                # Firestore에서 중첩 필드를 삭제하려면 별도 update 필요
                from google.cloud.firestore import DELETE_FIELD
                update_payload[f"layer2_state.party_states.{uid}"] = DELETE_FIELD

        self._room_ref(instance_id).update(update_payload)
        return {"status": new_status.value}

    def toggle_ready(self, uid: str, instance_id: str, party_id: str) -> dict:
        room = self._get_room(instance_id)
        if room.status != InstanceStatus.WAITING:
            raise AppError("GAME_ALREADY_STARTED")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if uid not in party.members:
            raise AppError("NOT_IN_THIS_PARTY")
        current = party.members[uid].is_ready
        self._room_ref(instance_id).update({
            f"parties.{party_id}.members.{uid}.is_ready": not current,
            "updated_at": _now(),
        })
        return {"is_ready": not current}

    # ── 캐릭터 선택 ──────────────────────────────────────────

    def select_character(self, uid: str, instance_id: str, party_id: str, character_id: str) -> dict:
        room = self._get_room(instance_id)
        if room.character_selection != "player":
            raise AppError("CHARACTER_SELECTION_AUTOMATIC")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if uid not in party.members:
            raise AppError("NOT_IN_THIS_PARTY")

        # 같은 파티 내 중복 체크
        for m in party.members.values():
            if m.uid != uid and m.character_id == character_id:
                raise AppError("CHARACTER_ALREADY_SELECTED")

        pub_data, priv_data = load_content(self.db, room.content_id)
        character_name = character_id
        for c in priv_data.get("characters", []):
            if c.get("character_id") == character_id:
                static = c.get("static") or {}
                name_i18n = static.get("name_i18n") or {}
                character_name = name_i18n.get(room.game_language) or static.get("name", character_id)
                break

        self._room_ref(instance_id).update({
            f"parties.{party_id}.members.{uid}.character_id": character_id,
            f"parties.{party_id}.members.{uid}.character_name": character_name,
            "updated_at": _now(),
        })
        return {"character_id": character_id, "character_name": character_name}

    # ── 게임 시작 ─────────────────────────────────────────────

    async def start_game(self, uid: str, instance_id: str) -> dict:
        room = self._get_room(instance_id)
        if room.host_uid != uid:
            raise AppPermissionError("HOST_ONLY_CAN_START")
        if room.status != InstanceStatus.WAITING:
            raise AppError("GAME_ALREADY_STARTED")
        for party in room.parties.values():
            for m in party.members.values():
                if m.status == MemberStatus.ACTIVE and m.uid != uid and not m.is_ready:
                    raise AppError("NOT_ALL_PLAYERS_READY")

        pub_data, priv_data = load_content(self.db, room.content_id)
        characters = priv_data.get("characters", [])
        events = priv_data.get("events", [])

        individual_activity_allowed = priv_data.get("individual_activity_allowed", False)
        temp_solo_allowed = priv_data.get("temp_solo_allowed", False)

        char_states = self.story_manager.init_char_states(
            characters, priv_data.get("initial_relations", [])
        )
        # 선택된 캐릭터 id 수집 → 가장 먼저 등장하는 이벤트의 world_state를 초기값으로 사용
        selected_ids = [
            m.character_id
            for p in room.parties.values()
            for m in p.members.values()
            if m.character_id
        ]
        intro_event = self.story_manager.find_intro_event(events, selected_ids)
        intro_world = intro_event.get("world_state") if intro_event else None
        world_state = self.story_manager.init_world_state(events, initial_world=intro_world)
        self.story_manager.activate_intro_event(
            events, world_state, char_states,
            intro_event_id=intro_event.get("event_id") if intro_event else None,
            active_char_ids=selected_ids,
        )
        now = _now()

        layer2_state: dict = {
            "turn_count": 0,
            "session_started_at": now,
            "char_states": char_states,
            "world_state": world_state,
            "consecutive": {
                "last_type": None, "count": 0,
                "risk_modifier": 1.0, "change_modifier": 1.0,
            },
        }

        # individual_activity_allowed: 파티별 독립 시간/장소/사건 상태 초기화
        if individual_activity_allowed:
            layer2_state["party_states"] = {
                pid: _init_party_state(world_state)
                for pid in room.parties
            }

        # 랜덤 배정 모드: 파티별 캐릭터 자동 배정
        party_updates: dict = {}
        if room.character_selection == "random":
            required = [c for c in characters if c.get("static", {}).get("required_appearance")]
            playable = [c for c in characters if c.get("static", {}).get("is_playable", True)
                        and c not in required]
            pool = required + playable

            for party_id, party in room.parties.items():
                active_members = [
                    uid_ for uid_, m in party.members.items()
                    if m.status == MemberStatus.ACTIVE
                ]
                random.shuffle(pool)
                assignment = {}
                for i, member_uid in enumerate(active_members):
                    if i < len(pool):
                        assignment[member_uid] = pool[i].get("character_id", "")
                for member_uid, char_id in assignment.items():
                    char_name = char_id
                    for c in characters:
                        if c.get("character_id") == char_id:
                            static = c.get("static") or {}
                            name_i18n = static.get("name_i18n") or {}
                            char_name = name_i18n.get(room.game_language) or static.get("name", char_id)
                            break
                    party_updates[f"parties.{party_id}.members.{member_uid}.character_id"] = char_id
                    party_updates[f"parties.{party_id}.members.{member_uid}.character_name"] = char_name
                    party.members[member_uid].character_id = char_id
                    party.members[member_uid].character_name = char_name

        # 모든 파티 status=active, 인스턴스 status=active
        for party_id, party_obj in room.parties.items():
            party_updates[f"parties.{party_id}.status"] = "active"
            party_updates[f"parties.{party_id}.timer_state"] = {
                "is_paused": False,
                "turn_started_at": now,
                "elapsed_before_pause": 0.0,
                "paused_at": None,
            }
            party_updates[f"parties.{party_id}.current_scene"] = {
                "status": SceneStatus.PROCESSING.value
            }

        # 룸 문서 update + 파티별 display_scene 플레이스홀더 저장을 하나의 배치로 커밋
        batch = self.db.batch()
        batch.update(self._room_ref(instance_id), {
            "status": InstanceStatus.ACTIVE.value,
            "layer2_state": _persistable_layer2(layer2_state),
            "individual_activity_allowed": individual_activity_allowed,
            "temp_solo_allowed": temp_solo_allowed,
            "turn_queue": [],
            "updated_at": now,
            **party_updates,
        })
        ds_col = _display_scene_col(self.db, instance_id)
        for party_id, party_obj in room.parties.items():
            for member_uid in party_obj.members:
                batch.set(ds_col.document(member_uid), {
                    "party_id": party_id,
                    "scene": {"status": SceneStatus.PROCESSING.value},
                    "updated_at": now,
                })
        batch.commit()

        # 파티별 첫 장면 생성 (병렬 처리)
        import asyncio
        party_ids = list(room.parties.keys())

        async def gen_party_scene(party_id: str):
            try:
                result = await self._generate_party_scene(
                    instance_id=instance_id,
                    party_id=party_id,
                    content_id=room.content_id,
                    pub_data=pub_data,
                    priv_data=priv_data,
                    layer2_state=layer2_state,
                    members_actions=[],
                    room=room,
                    is_first=True,
                )
                return party_id, result
            except Exception as e:
                logger.error(f"Failed to generate first scene for party {party_id}: {e}", exc_info=True)
                party_obj = room.parties.get(party_id)
                _commit_room_and_display_scenes(
                    self.db, instance_id,
                    {f"parties.{party_id}.current_scene": {"status": SceneStatus.ERROR.value}},
                    party_id,
                    {member_uid: {"status": SceneStatus.ERROR.value} for member_uid in party_obj.members} if party_obj else None,
                )
                return party_id, None

        results = await asyncio.gather(*[gen_party_scene(pid) for pid in party_ids])

        # 최초 시작: 도입 사건 기준 전체 캐릭터 목표 초기 생성 (싱글 시작과 동일)
        goals_updated = False
        if intro_event:
            from app.shared.vertex_ai_service import VertexAIService
            await _update_char_goals_impl(
                VertexAIService(),
                char_states=layer2_state.get("char_states", {}),
                characters=characters,
                event_name=intro_event.get("name", ""),
                curr_stage=1,
            )
            goals_updated = True

        # 첫 장면 state_changes를 공유 layer2_state에 반영 후 1회 저장.
        # 병렬 생성 중 동시 변경을 피하기 위해 gather 완료 후 순차 적용한다.
        applied = False
        for party_id, result in results:
            if not result:
                continue
            state_changes = result.get("state_changes") or {}
            if not state_changes:
                continue
            party = room.parties.get(party_id)
            player_character_ids = [
                m.character_id for m in (party.members.values() if party else [])
                if m.status == MemberStatus.ACTIVE and m.character_id
            ]
            self.story_manager.apply_state_changes(
                layer2_state, state_changes,
                events=priv_data.get("events", []),
                characters=priv_data.get("characters", []),
                characters_on_scene=result["scene"].get("characters_on_scene"),
                player_character_ids=player_character_ids or None,
            )
            applied = True
        if applied or goals_updated:
            self._room_ref(instance_id).update({
                "layer2_state": _persistable_layer2(layer2_state),
                "updated_at": _now(),
            })

        return {"status": "active", "party_count": len(party_ids)}

    # ── 장면 생성 ─────────────────────────────────────────────

    async def _generate_party_scene(
        self,
        instance_id: str,
        party_id: str,
        content_id: str,
        pub_data: dict,
        priv_data: dict,
        layer2_state: dict,
        members_actions: list[dict],
        room: "MultiInstance",
        is_first: bool = False,
        coin_balances: dict[str, int] | None = None,
        settle_charge=None,
    ) -> dict:
        """파티 전용 AI 장면 생성 → Firestore parties.{party_id}.current_scene 업데이트.

        members_actions: [{"uid", "character_id", "choice_text"}, ...]
        동기 모드에서는 파티 전원의 행동이 묶여 들어옴.
        coin_balances: {uid: 차감 후 잔액}. 멤버별 display_scene에 실어 Room SSE로
        전달한다(멀티는 행동 제출 응답에 잔액을 담을 수 없어 이 경로로 동기화한다).
        """
        from app.shared.context_builder import ContextBuilder
        from app.shared.vertex_ai_service import VertexAIService
        from app.shared.rag_service import RagService
        from app.domains.game.services.temp_char_service import TempCharService

        context_builder = ContextBuilder()
        ai_service = VertexAIService()
        rag_service = RagService(self.db)
        temp_char_svc = TempCharService()

        # individual_activity_allowed 환경에서는 파티별 actor_state 사용
        actor_layer2 = _build_actor_layer2(layer2_state, party_id)

        # 멤버 행동 텍스트 결합 (캐릭터 id: 행동 형태)
        choice_text: str | None = None
        if members_actions:
            if len(members_actions) == 1:
                cid = members_actions[0].get("character_id") or ""
                ct = members_actions[0].get("choice_text") or ""
                choice_text = f"{cid}: {ct}" if cid else ct
            else:
                parts = []
                for ma in members_actions:
                    cid = ma.get("character_id") or ""
                    action = ma.get("choice_text") or ""
                    parts.append(f"{cid}: {action}" if cid else action)
                choice_text = "\n".join(parts)

        # 씬 청크: 자유 플레이면 벡터 검색, 아니면 이벤트 기반 RAG
        if layer2_state.get("free_play", False):
            scene_chunks = await _fetch_free_play_chunks(content_id, actor_layer2, choice_text, priv_data)
        else:
            scene_chunks = await _fetch_scene_chunks(rag_service, content_id, actor_layer2)
            _resolve_scene_text(scene_chunks, priv_data.get("context", ""))

        stage_summary: str | None = None
        if not is_first:
            s = collect_stage_summaries(actor_layer2)
            if s:
                stage_summary = s

        party = room.parties.get(party_id)
        player_character_ids = [
            m.character_id for m in (party.members.values() if party else [])
            if m.status == MemberStatus.ACTIVE and m.character_id
        ]
        # 직접 입력 주소록에서 삽입한 {npc:이름}/{nick:닉네임}/{이름} 토큰을 character_id로 치환
        if party:
            choice_text = _resolve_ref_tokens(choice_text, room, party)
        system_prompt, user_msg = context_builder.build_game_prompt(
            characters=priv_data.get("characters", []),
            background=priv_data.get("background", {}),
            is_adult=pub_data.get("is_adult", False),
            layer2_state=actor_layer2,
            events=priv_data.get("events", []),
            choice_text=choice_text,
            scene_chunks=scene_chunks,
            stage_summary=stage_summary,
            game_rules=priv_data.get("game_rules", ""),
            scenes_meta=priv_data.get("scenes", []),
            game_language=room.game_language or "ko",
            is_multiplayer=True,
            player_character_ids=player_character_ids,
            prev_characters_on_scene=(party.current_scene or {}).get("characters_on_scene") if party else None,
        )

        try:
            scene_data, ai_cost_krw = await ai_service.generate_scene(system_prompt, user_msg, num_players=len(player_character_ids), is_adult=pub_data.get("is_adult", False))
        except ContentSafetyError as e:
            logger.warning(f"Party scene blocked by safety filter (instance={instance_id}, party={party_id}, is_adult={pub_data.get('is_adult', False)})")
            scene_data = _safety_fallback_scene()
            ai_cost_krw = 0.0
            if e.is_violation and members_actions:
                _custom_uids = [
                    ma["uid"] for ma in members_actions
                    if (ma.get("choice_text") or "").strip() and not (ma.get("choice_text") or "").startswith("[")
                ]
                warning = None
                for _vuid in (_custom_uids or [ma["uid"] for ma in members_actions]):
                    # warning = record_safety_ban(self.db, _vuid).get("warning")
                    warning = "콘텐츠 안전 정책에 의해 거부되었습니다."
                if warning:
                    scene_data["warning_message"] = warning
        scene_data["scene_id"] = str(uuid.uuid4())[:8]
        scene_data["status"] = SceneStatus.READY.value

        content_char_ids = [c.get("character_id", "") for c in priv_data.get("characters", [])]
        scene_data = temp_char_svc.resolve_scene_characters(
            scene_data=scene_data,
            content_character_ids=content_char_ids,
        )

        # temp→real 병합 (주소록에 있는 캐릭터는 대상 제외)
        char_links = scene_data.pop("char_links", None) or []
        _content_id_set = set(content_char_ids)
        _known_ids = {kc.get("character_id", "") for kc in (party.known_characters or [])} | set(player_character_ids)
        for link in char_links:
            temp_id = link.get("temp_char_id", "")
            real_id = link.get("real_char_id", "")
            if not (temp_id.startswith("temp_") and real_id in _content_id_set and real_id not in _known_ids):
                if temp_id or real_id:
                    logger.warning(f"char_links rejected ({temp_id}→{real_id}): invalid or known target")
                continue
            try:
                _merge_char_link_state(layer2_state, scene_data, temp_id, real_id)
            except Exception as e:
                logger.warning(f"char_links merge failed ({temp_id}→{real_id}): {e}")

        state_changes = scene_data.pop("state_changes", {})
        scene_data.pop("referenced_scene_id", None)
        scene_data.pop("referenced_scene_position", None)
        scene_data.pop("history_reference_need", None)

        # 멀티플레이: 플레이어 character_id 이외의 choice는 NPC 행동으로 분리하여 다음 씬에 반영
        _split_npc_actions(scene_data, set(player_character_ids))

        # 배경 이미지: 글로벌 풀(시대·장소·스타일)에서 조회해 씬에 부착.
        # 캐시 미스 시 백그라운드 생성(다음 턴부터 캐시) + 이전 배경/커버 이미지 폴백. 과금 없음.
        self._apply_pool_background(
            scene_data, content_id, priv_data, actor_layer2, party, self._resolve_style(room),
            pub_data=pub_data,
        )

        # character_id를 표시 이름(닉네임/호칭/역할)으로 치환한 표시용 씬을 멤버별로 생성
        # (닉네임 비공개 시에도 본인 닉네임은 본인 표시본에만 노출되도록 뷰어별로 맵을 따로 만든다)
        chars = priv_data.get("characters", [])
        char_states = layer2_state.get("char_states", {})
        # AI 호출과 겹쳐 돌던 차감을 여기서 확정한다. 씬을 커밋하기 전에 확인해야
        # 차감이 실패한 턴의 씬이 남지 않는다(실패는 호출부로 전파).
        if settle_charge is not None:
            coin_balances = await settle_charge()

        display_scenes: dict[str, dict] = {}
        if party:
            for member_uid, member in party.members.items():
                if member.status not in (MemberStatus.ACTIVE, MemberStatus.SOLO):
                    continue
                id_to_nickname = self._id_to_nickname_map(room, viewer_uid=member_uid)
                display_scenes[member_uid] = _build_display_scene(
                    scene_data, chars, char_states, id_to_nickname, room.game_language,
                    viewer_id=member.character_id,
                )
                member_balance = (coin_balances or {}).get(member_uid)
                if member_balance is not None:
                    display_scenes[member_uid]["coin_balance"] = member_balance

        known_characters = _merge_known_characters(
            party.known_characters if party else [],
            scene_data, priv_data.get("characters", []), set(player_character_ids),
            room.game_language,
        )

        update_payload: dict = {
            f"parties.{party_id}.current_scene": scene_data,
            f"parties.{party_id}.known_characters": known_characters,
            "updated_at": _now(),
        }
        _commit_room_and_display_scenes(self.db, instance_id, update_payload, party_id, display_scenes)

        return {
            "scene": scene_data, "display_scenes": display_scenes,
            "state_changes": state_changes, "ai_cost_krw": ai_cost_krw,
        }

    def _resolve_style(self, room: "MultiInstance") -> "ImageStyle":
        """방 설정의 배경 이미지 스타일을 반환한다 (미설정/무효 시 GAME_CG)."""
        from app.models.image import ImageStyle
        try:
            return ImageStyle(room.image_style) if room.image_style else ImageStyle.GAME_CG
        except ValueError:
            return ImageStyle.GAME_CG

    _NIGHT_PERIODS = frozenset({"밤", "night", "저녁", "새벽", "dawn", "evening"})

    def _apply_pool_background(
        self, scene_data: dict, content_id: str, priv_data: dict,
        layer2_state: dict, party: "Party | None", style: "ImageStyle",
        pub_data: dict | None = None,
    ) -> None:
        """글로벌 배경 풀에서 (시대·장소·스타일·시간대) 배경을 조회해 scene_data에 부착한다.

        시간/장소에 변화가 없으면 이전 배경(사용자 생성 장면 이미지 포함)을 유지한다.
        변화가 있을 때만 풀 조회·생성을 수행한다.
        멀티 배경은 백엔드 자체 동작이므로 보석을 차감하지 않는다.

        조회는 media를 부르지 않는다 — 풀은 shared의 Firestore 캐시다. media가 필요한
        것은 **캐시가 비었을 때 채우는 마지막 한 자리**뿐이고, 그 import는 거기에 있다.
        """
        era = (priv_data.get("background") or {}).get("era", "")
        ws = (layer2_state.get("world_state") or {})
        site = ws.get("current_site") or {}
        location = " ".join(filter(None, [site.get("region", ""), site.get("place", "")]))
        cover_url = (pub_data or {}).get("thumbnail_url", "")

        # 장소가 없으면 풀 조회/생성 불가 → 커버 이미지 폴백
        if not location:
            if cover_url:
                scene_data["background_image_url"] = cover_url
            return

        # 시간대: day/night 정규화
        raw_tp = ((ws.get("current_time") or {}).get("time_period") or "").strip().lower()
        time_period = "night" if raw_tp in self._NIGHT_PERIODS else "day"

        # 이전 턴과 시간/장소 비교 — 변화 없으면 이전 배경 유지
        prev_scene = (party.current_scene or {}) if party else {}
        prev_bg = prev_scene.get("background_image_url")
        if prev_bg:
            prev_ws = (party.current_scene or {}).get("_pool_ctx") if party else None
            if prev_ws and prev_ws.get("location") == location and prev_ws.get("time_period") == time_period:
                scene_data["background_image_url"] = prev_bg
                scene_data["_pool_ctx"] = prev_ws
                return

        # 풀 조회용 컨텍스트를 씬에 기록 (다음 턴 비교용)
        scene_data["_pool_ctx"] = {"location": location, "time_period": time_period}

        # world_state 사본에 정규화된 time_period 주입 (프롬프트 생성용)
        ws = dict(ws)
        ct = ws.get("current_time") or {}
        ws["current_time"] = {**ct, "time_period": time_period}

        pooled_url = BackgroundImagePoolService(self.db).get_image_url(
            era, location, style, time_period)
        if pooled_url:
            scene_data["background_image_url"] = pooled_url
            return

        # 캐시 미스: 이전 배경 → 커버 이미지 순으로 폴백
        if prev_bg:
            scene_data["background_image_url"] = prev_bg
        elif cover_url:
            scene_data["background_image_url"] = cover_url

        # 백그라운드 생성 (응답을 막지 않음). 모듈 레벨 집합으로 태스크 참조를 유지한다.
        task = asyncio.create_task(self._fill_pool_background(
            content_id=content_id,
            era=era,
            location=location,
            world_state=ws,
            style=style,
            scene_data=scene_data,
            time_period=time_period,
        ))
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)

    def _fill_pool_background(self, **kwargs):
        """풀 굽기를 media-api에 넘긴다. media-api가 없으면 여기서 직접 굽는다.

        **여기가 game에 남은 마지막 media 호출이다.** `MEDIA_API_URL`이 채워지면 이
        import는 실행되지 않고, app-api 이미지에서 `requirements/media.txt`가 빠질 수
        있다. 비어 있는 동안에는 예전과 똑같이 돈다 — media-api를 띄우기 전에도,
        로컬에서도 안 깨진다.
        """
        base = (get_settings().media_api_url or "").rstrip("/")
        if base:
            payload = {**kwargs, "style": kwargs["style"].value}
            return call_internal_quietly(f"{base}/internal/pool-background", payload)

        from app.domains.media.services.image_gen_service import ImageGenService

        return ImageGenService(self.db).generate_pool_background(**kwargs)

    # ── 행동 제출 ─────────────────────────────────────────────

    async def submit_action(
        self, uid: str, instance_id: str, party_id: str, req: ActionSubmitRequest
    ) -> dict:
        # 제재 확인과 등급 조회가 같은 users 문서를 쓰므로 한 번만 읽는다.
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        assert_not_banned_data(user_data)
        room = self._get_room(instance_id)
        if room.status != InstanceStatus.ACTIVE:
            raise AppError("GAME_NOT_ACTIVE")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if uid not in party.members:
            raise AppError("NOT_IN_THIS_PARTY")

        member = party.members[uid]
        my_cid = member.character_id

        # 일일 한도 확인. 멀티에는 이 검사가 아예 없어서 한도를 무제한 우회할 수
        # 있었고, 사용량·비용도 집계되지 않아 서버 예산 캡에 멀티 트래픽이
        # 잡히지 않았다. 모더레이션(자체 AI 호출)보다 먼저 막는다.
        # 반환값은 이번 행동을 쓰고 남는 횟수다. 싱글과 같은 방식으로 응답에
        # 실어, 클라이언트가 다음 행동을 고르기 전에 한도를 알 수 있게 한다.
        daily_remaining = self.monitor.check_limit(uid, RequestType.GAME_NEXT, user_data)

        def _with_quota(payload: dict) -> dict:
            return {**payload, "daily_remaining": daily_remaining}

        # 커스텀 텍스트 입력 모더레이션 — 과금·기록 전에 입력 자체를 판정한다.
        # 차단 시 코인 미차감 + 안전 위반 제재 누적(입력 기준). 판정 실패는 통과(fail-open).
        # NSFW 허용 콘텐츠(is_adult)는 모더레이션을 건너뛰고 장면 생성 AI 자체의
        # 안전 설정에 맡긴다(이미지/비디오 생성과 동일한 정책).
        if req.custom_text:
            pub_data, _ = load_content(self.db, room.content_id)
            if not pub_data.get("is_adult", False):
                from app.shared.moderation_service import check_text
                mod = await check_text(
                    self.db, uid, "custom_text", req.custom_text,
                    is_adult=False, content_id=room.content_id,
                )
                if not mod.allowed:
                    viol = record_safety_ban(self.db, uid)
                    return {
                        "blocked": True,
                        "coin_spent": 0,
                        "warning_message": viol.get("warning") or _SAFETY_WARNING,
                        "categories": [{"key": d.key, "confidence": d.confidence} for d in mod.category_details],
                    }

        # ── 솔로 행동 (모드 무관, 항상 개별 처리) ────────────────
        if member.status == MemberStatus.SOLO:
            return _with_quota(_filter_choices_for_player(
                await self._process_solo_turn(uid, instance_id, party_id, party, room, req),
                my_cid,
            ))

        # 행동 기록
        choice_text = _resolve_choice_text(req, party.current_scene)
        is_custom = _is_custom_action(req)
        # 코인 차감은 모드와 무관하게 씬 처리 시점(백그라운드)으로 미룬다.
        # 동기 모드는 파티 전원 제출 후 _maybe_trigger_sync의 생성 태스크에서 일괄 차감하고,
        # async는 _process_async_turn의 생성 태스크에서 차감한다.
        self._room_ref(instance_id).update({
            f"parties.{party_id}.members.{uid}.action_submitted": True,
            f"parties.{party_id}.members.{uid}.submitted_action": {
                "choice_id": req.choice_id,
                "custom_text": req.custom_text,
            },
            "updated_at": _now(),
        })

        if room.game_mode == "async":
            # ── 실시간: 씬 처리 중이면 대기, 아니면 즉시 처리 ───────
            refreshed = self._get_room(instance_id)
            rp = refreshed.parties[party_id]
            current_scene = rp.current_scene or {}
            if current_scene.get("status") == SceneStatus.PROCESSING.value:
                # 인스턴스 재시작으로 백그라운드 태스크가 소실된 경우 복구
                if refreshed.updated_at and (_now() - refreshed.updated_at).total_seconds() > 120:
                    logger.warning(f"Stuck processing detected (instance={instance_id}, party={party_id}), re-triggering")
                    return _with_quota(_filter_choices_for_player(
                        await self._process_async_turn(
                            uid, instance_id, party_id, refreshed, choice_text, is_custom),
                        my_cid,
                    ))
                return _with_quota({"queued": True, "message": "이전 행동 처리 중..."})
            return _with_quota(_filter_choices_for_player(
                await self._process_async_turn(
                    uid, instance_id, party_id, refreshed, choice_text, is_custom),
                my_cid,
            ))

        # ── 동기: 파티 전원 제출 대기 ────────────────────────────
        refreshed = self._get_room(instance_id)
        refreshed_party = refreshed.parties[party_id]
        all_submitted = all(
            m.action_submitted
            for m in refreshed_party.members.values()
            if m.status == MemberStatus.ACTIVE
        )
        if not all_submitted:
            return _with_quota({"waiting": True, "message": "다른 파티원의 행동을 기다리는 중..."})

        # 파티 전원 제출 완료 → 큐에 파티 단위 항목 적재
        members_actions = [
            {
                "uid": m.uid,
                "character_id": m.character_id,
                "choice_text": _resolve_choice_text(
                    ActionSubmitRequest(**(m.submitted_action or {})),
                    refreshed_party.current_scene,
                ) if m.submitted_action else None,
                # 과금 단가는 큐에 적재할 때 확정한다. 나중에 문자열만 보고
                # 되짚으면 선택지와 커스텀 입력을 구분할 수 없다.
                "is_custom": _is_custom_action(
                    ActionSubmitRequest(**(m.submitted_action or {}))
                ) if m.submitted_action else False,
            }
            for m in refreshed_party.members.values()
            if m.status == MemberStatus.ACTIVE
        ]
        # 미응답 턴 누적 시 변화 힌트 추가 (콘텐츠 설정 기준)
        missed = refreshed_party.consecutive_no_response
        if missed > 0:
            _, priv = load_content(self.db, room.content_id)
            content_timeout_change = priv.get("timeout_change", "none")
            if content_timeout_change != "none":
                hint = f"[{missed}턴 경과: {content_timeout_change} 수준의 세계 변화 적용]"
                members_actions.append({"uid": "", "character_id": None, "choice_text": hint})

        _enqueue(self._room_ref(instance_id), {
            "actor_id": party_id,
            "actor_type": "party",
            "submitted_at": _now().isoformat(),
            "members_actions": members_actions,
        })

        # 모든 파티/솔로 큐 적재 완료 여부 확인
        return _with_quota(_filter_choices_for_player(
            await self._maybe_trigger_sync(instance_id, party_id),
            my_cid,
        ))

    async def _process_async_turn(
        self, uid: str, instance_id: str, party_id: str,
        room: "MultiInstance", choice_text: str | None, is_custom: bool,
    ) -> dict:
        """실시간 모드: 큐 순서대로 처리, 미응답 경과 시간만큼 변화 반영.
        processing 상태 반영까지만 동기로 처리하고, 코인 차감과 실제 AI 생성/커밋은
        백그라운드로 넘겨 이 호출이 Cloud Run 요청 timeout에 걸리지 않게 한다.
        차감은 환불 여부를 판단하는 지점(AI 생성 try) 이전에 완료하고, 환불은 그 자리에서
        동기로 처리해 잔액을 SSE 페이로드에 실어 보낸다.
        결과는 Room SSE 스트림(방 문서 + display_scene 서브컬렉션 watch)으로 전달된다."""
        # 타이머는 콘텐츠 로드 전부터 돌린다. 생성 태스크 안에서 시작하면 여기서
        # 쓰는 Firestore 왕복이 totalMs에서 통째로 빠져 싱글 턴과 비교할 수 없다.
        timer = PhaseTimer()
        pub_data, priv_data = load_content(self.db, room.content_id)
        layer2_state = _load_layer2(self.db, instance_id, room)

        # 호출부에서 제출 직후의 최신 room을 전달하므로 재조회 없이 사용한다.
        party = room.parties[party_id]
        member = party.members[uid]

        # 경과 시간 기반 변화 힌트
        elapsed_secs = party.timer_state.elapsed_seconds()
        members_actions = [{"uid": uid, "character_id": member.character_id, "choice_text": choice_text}]
        content_timeout_change = priv_data.get("timeout_change", "none")
        if elapsed_secs > 60 and content_timeout_change != "none":
            elapsed_min = int(elapsed_secs // 60)
            hint = f"[{elapsed_min}분 경과: {content_timeout_change} 수준의 세계 변화 적용]"
            members_actions.append({"uid": "", "character_id": None, "choice_text": hint})

        # 씬 처리 시작
        now = _now()
        processing_update: dict = {
            f"parties.{party_id}.current_scene": {"status": SceneStatus.PROCESSING.value},
            f"parties.{party_id}.timer_state.is_paused": True,
            f"parties.{party_id}.timer_state.paused_at": now,
            "updated_at": now,
        }
        _commit_room_and_display_scenes(
            self.db, instance_id, processing_update, party_id,
            {member_uid: {"status": SceneStatus.PROCESSING.value} for member_uid in party.members},
        )
        timer.mark("prepare")

        def _restore_after_failure(body: str, coin_balance: int | None) -> None:
            """이전 씬 복원 + 타이머 재개 + 제출 플래그 해제(재시도 가능) + 실패 알림.
            coin_balance는 알림에 실어 보내 클라이언트가 로컬 잔액을 서버 값으로 맞추게 한다."""
            error_restore: dict = {
                f"parties.{party_id}.current_scene": party.current_scene or {"status": SceneStatus.ERROR.value},
                f"parties.{party_id}.timer_state.is_paused": False,
                f"parties.{party_id}.timer_state.paused_at": None,
                f"parties.{party_id}.members.{uid}.action_submitted": False,
                f"parties.{party_id}.members.{uid}.submitted_action": None,
            }
            _commit_room_and_display_scenes(
                self.db, instance_id, error_restore, party_id,
                {
                    member_uid: _load_display_scene(self.db, instance_id, member_uid) or {"status": SceneStatus.ERROR.value}
                    for member_uid in party.members
                },
            )
            _send_scene_push(
                self.db, instance_id, party, pub_data.get("title", ""),
                body=body,
                notif_type="scene_error",
                coin_balances={uid: coin_balance} if coin_balance is not None else None,
            )

        async def _generate_and_commit() -> None:
            # 차감은 AI 호출보다 항상 짧게 끝나므로 결과를 기다리지 않고 띄워만 두고,
            # 씬을 커밋하기 직전(_generate_party_scene)에 확정한다.
            charge_task = asyncio.create_task(asyncio.to_thread(
                _charge_coin, self.db, uid, is_custom, room.content_id,
                layer2_state.get("free_play", False),
            ))

            async def _settle() -> dict[str, int]:
                _amount, _is_custom, balance = await charge_task
                return {uid: balance}

            try:
                result = await self._generate_party_scene(
                    instance_id=instance_id,
                    party_id=party_id,
                    content_id=room.content_id,
                    pub_data=pub_data,
                    priv_data=priv_data,
                    layer2_state=layer2_state,
                    members_actions=members_actions,
                    room=room,
                    settle_charge=_settle,
                )
            except Exception:
                # 차감 결과를 확정한 뒤 되돌린다. 차감 자체가 실패해 여기 온 경우엔
                # 되돌릴 것이 없고, 프론트 로컬 잔액과 서버 값이 어긋난 상황이다.
                try:
                    charged_amount, charged_is_custom, _balance = await charge_task
                except AppError:
                    logger.warning(f"Async turn coin charge failed (instance={instance_id}, uid={uid})")
                    _restore_after_failure("코인이 부족합니다.", _coin_balance(self.db, uid))
                    return
                except Exception:
                    # 잔액 부족이 아닌 오류(Firestore 장애 등). 여기서 빠져나가면
                    # 파티가 PROCESSING에 갇혀 120초 stuck 복구를 기다려야 한다.
                    logger.error(
                        f"Async turn coin charge errored (instance={instance_id}, uid={uid})",
                        exc_info=True,
                    )
                    _restore_after_failure(
                        "일시적인 오류로 처리하지 못했습니다. 다시 시도해 주세요.",
                        _coin_balance(self.db, uid),
                    )
                    return
                logger.error(
                    f"Async scene generation failed (instance={instance_id}, party={party_id})",
                    exc_info=True,
                )
                refunded_balance = _refund_coin(self.db, uid, charged_amount, charged_is_custom, room.content_id)
                _restore_after_failure("씬 생성에 실패했습니다. 다시 시도해 주세요.", refunded_balance)
                return

            scene, state_changes = result["scene"], result.get("state_changes", {})
            if state_changes:
                self.story_manager.apply_state_changes(
                    layer2_state, state_changes,
                    events=priv_data.get("events", []),
                    characters=priv_data.get("characters", []),
                    player_character_ids=[member.character_id] if member.character_id else None,
                )

            # 멀티 자유 플레이 전환/복귀
            ws = layer2_state.get("world_state", {})
            if layer2_state.get("free_play", False):
                if ws.get("active_event_ids"):
                    layer2_state["free_play"] = False
            else:
                if (
                    not ws.get("active_event_ids")
                    and not ws.get("possible_event_ids")
                    and bool(ws.get("finished_event_ids"))
                ):
                    layer2_state["free_play"] = True

            timer.mark("generate")
            self._commit_party_turn(
                instance_id, party_id, party, layer2_state, scene, choice_text, priv_data,
                display_scenes=result.get("display_scenes"),
                uid=uid,
            )
            _record_play_turns(self.db, [uid])
            self.monitor.record_shared_usage(
                [uid], RequestType.GAME_NEXT, result.get("ai_cost_krw", 0.0),
            )
            timer.mark("commit")
            timing = timer.fields()
            logger.info(
                f"async turn timing: {PhaseTimer.render(timing)}",
                extra={
                    "instanceId": instance_id,
                    "partyId": party_id,
                    "turnMode": "multi",
                    "partyMode": "async",
                    **rag_fields(layer2_state.get("free_play", False)),
                    **timing,
                },
            )

            # 큐에 대기 중인 다음 행동 처리
            refreshed = self._get_room(instance_id)
            rp = refreshed.parties.get(party_id)
            if rp:
                queued = [m for m in rp.members.values() if m.action_submitted]
                if queued:
                    next_m = queued[0]
                    next_action = next_m.submitted_action or {}
                    next_req = ActionSubmitRequest(**next_action)
                    next_text = _resolve_choice_text(next_req, rp.current_scene)
                    next_task = asyncio.create_task(
                        self._process_async_turn(
                            next_m.uid, instance_id, party_id, refreshed, next_text,
                            _is_custom_action(next_req))
                    )
                    _BG_TASKS.add(next_task)
                    next_task.add_done_callback(_BG_TASKS.discard)
                else:
                    _send_scene_push(self.db, instance_id, rp, pub_data.get("title", ""), exclude_uid=uid, body="입력이 활성화되었습니다.")

        task = asyncio.create_task(_generate_and_commit())
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)

        return {"waiting": False, "queued": True, "message": "처리 중입니다..."}

    async def _process_solo_turn(
        self, uid: str, instance_id: str, party_id: str,
        party: "Party", room: "MultiInstance", req: ActionSubmitRequest,
    ) -> dict:
        """솔로 행동: 개별 씬 생성, char_states/사건 stage는 공유 world에 반영, 시간/장소는 solo actor_state에 반영"""
        timer = PhaseTimer()
        pub_data, priv_data = load_content(self.db, room.content_id)
        layer2_state = _load_layer2(self.db, instance_id, room)
        choice_text = _resolve_choice_text(req, party.current_scene)
        # 직접 입력 주소록에서 삽입한 {npc:이름}/{nick:닉네임}/{이름} 토큰을 character_id로 치환
        choice_text = _resolve_ref_tokens(choice_text, room, party)

        # 차감은 AI 호출보다 항상 짧게 끝나므로 결과를 기다리지 않고 띄워만 두고,
        # 생성이 끝난 뒤(씬을 저장하기 전) 확정한다. 잔액은 응답에 실어 보낸다.
        charge_task = asyncio.create_task(asyncio.to_thread(
            _charge_coin, self.db, uid, _is_custom_action(req), room.content_id,
            layer2_state.get("free_play", False),
        ))

        member = party.members[uid]
        actor_layer2 = _build_actor_layer2(layer2_state, uid)

        from app.shared.context_builder import ContextBuilder
        from app.shared.vertex_ai_service import VertexAIService
        from app.shared.rag_service import RagService
        from app.domains.game.services.temp_char_service import TempCharService

        context_builder = ContextBuilder()
        ai_service = VertexAIService()
        rag_service = RagService(self.db)
        temp_char_svc = TempCharService()
        timer.mark("prepare")

        # 생성 단계 실패 시 차감 코인을 환불한다.
        try:
            previous = self.db.collection(_COLLECTION).document(instance_id)\
                .collection("solo_scenes").document(uid).get()
            previous_scene = (previous.to_dict() or {}).get("scene", {}) if previous.exists else (party.current_scene or {})
            if layer2_state.get("free_play", False):
                scene_chunks = await _fetch_free_play_chunks(room.content_id, actor_layer2, choice_text, priv_data)
            else:
                scene_chunks = await _fetch_scene_chunks(rag_service, room.content_id, actor_layer2)
                _resolve_scene_text(scene_chunks, priv_data.get("context", ""))
            timer.mark("rag")

            system_prompt, user_msg = context_builder.build_game_prompt(
                characters=priv_data.get("characters", []),
                background=priv_data.get("background", {}),
                is_adult=pub_data.get("is_adult", False),
                layer2_state=actor_layer2,
                events=priv_data.get("events", []),
                choice_text=choice_text,
                scene_chunks=scene_chunks,
                stage_summary=collect_stage_summaries(actor_layer2),
                game_rules=priv_data.get("game_rules", ""),
                scenes_meta=priv_data.get("scenes", []),
                game_language=room.game_language or "ko",
                is_multiplayer=True,
                player_character_ids=[member.character_id] if member.character_id else None,
                prev_characters_on_scene=previous_scene.get("characters_on_scene"),
            )

            try:
                scene_data, ai_cost_krw = await ai_service.generate_scene(system_prompt, user_msg, is_adult=pub_data.get("is_adult", False))
            except ContentSafetyError as e:
                logger.warning(f"Solo scene blocked by safety filter (instance={instance_id}, party={party_id}, is_adult={pub_data.get('is_adult', False)})")
                scene_data = _safety_fallback_scene()
                ai_cost_krw = 0.0
                if e.is_violation:
                    # viol = record_safety_ban(self.db, uid)
                    # scene_data["warning_message"] = viol["warning"]
                    scene_data["warning_message"] = "콘텐츠 안전 정책에 의해 거부되었습니다."
            timer.mark("ai")
        except Exception:
            # 실패 복구: 차감 코인 환불 + 이전 솔로 씬 그대로 응답 (재시도 가능)
            logger.error(
                f"Solo scene generation failed (instance={instance_id}, party={party_id})",
                exc_info=True,
            )
            # 차감 결과를 확정한 뒤 되돌린다(차감 자체가 실패했으면 되돌릴 것이 없다).
            try:
                charged_amount, charged_is_custom, coin_balance = await charge_task
            except AppError:
                raise
            refunded_balance = _refund_coin(self.db, uid, charged_amount, charged_is_custom, room.content_id)
            prev = self.db.collection(_COLLECTION).document(instance_id)\
                .collection("solo_scenes").document(uid).get()
            prev_display = prev.to_dict().get("display_scene") if prev.exists else _load_display_scene(self.db, instance_id, uid)
            return {
                "display_scene": prev_display,
                "is_solo": True,
                "coin_balance": refunded_balance if refunded_balance is not None else coin_balance,
                "warning_message": "씬 생성에 실패했습니다. 다시 시도해 주세요.",
            }
        # 겹쳐 돌던 차감 확정 — 저장 전에 확인해야 차감 실패한 턴의 씬이 남지 않는다.
        _amount, _is_custom, coin_balance = await charge_task

        scene_data["scene_id"] = str(uuid.uuid4())[:8]
        scene_data["status"] = SceneStatus.READY.value
        content_char_ids = [c.get("character_id", "") for c in priv_data.get("characters", [])]
        scene_data = temp_char_svc.resolve_scene_characters(
            scene_data=scene_data,
            content_character_ids=content_char_ids,
        )

        # temp→real 병합 (주소록에 있는 캐릭터는 대상 제외)
        char_links = scene_data.pop("char_links", None) or []
        _content_id_set = set(content_char_ids)
        _known_ids = {kc.get("character_id", "") for kc in (party.known_characters or [])}
        if member.character_id:
            _known_ids.add(member.character_id)
        for link in char_links:
            temp_id = link.get("temp_char_id", "")
            real_id = link.get("real_char_id", "")
            if not (temp_id.startswith("temp_") and real_id in _content_id_set and real_id not in _known_ids):
                if temp_id or real_id:
                    logger.warning(f"char_links rejected ({temp_id}→{real_id}): invalid or known target")
                continue
            try:
                _merge_char_link_state(layer2_state, scene_data, temp_id, real_id)
            except Exception as e:
                logger.warning(f"char_links merge failed ({temp_id}→{real_id}): {e}")

        state_changes = scene_data.pop("state_changes", {})
        scene_data.pop("history_reference_need", None)

        # 멀티플레이: 플레이어 character_id 이외의 choice는 NPC 행동으로 분리하여 다음 씬에 반영
        _solo_cid = member.character_id
        _split_npc_actions(scene_data, {_solo_cid} if _solo_cid else set())

        # 배경 이미지: 글로벌 풀에서 조회 + 캐시 미스 시 백그라운드 생성 (과금 없음, 방 설정 스타일)
        self._apply_pool_background(
            scene_data, room.content_id, priv_data, actor_layer2, party, self._resolve_style(room),
            pub_data=pub_data,
        )

        # char_states, event stage → 공유 world 반영
        # current_time/site → layer2_state.party_states[uid] 반영 (actor_id=uid)
        if state_changes:
            self.story_manager.apply_state_changes(
                layer2_state, state_changes,
                events=priv_data.get("events", []),
                characters=priv_data.get("characters", []),
                actor_id=uid,
                player_character_ids=[member.character_id] if member.character_id else None,
            )

        turn = layer2_state.get("turn_count", 0) + 1
        history_entry = _save_turn_history(
            self.db, instance_id, actor_id=uid, turn=turn, scene=scene_data, choice_text=choice_text,
        )
        layer2_state["turn_count"] = turn
        layer2_state["choices_history"] = (layer2_state.get("choices_history", []) + [history_entry])[-20:]
        self._room_ref(instance_id).update({
            "layer2_state": _persistable_layer2(layer2_state), "updated_at": _now(),
        })

        id_to_nickname = self._id_to_nickname_map(room, viewer_uid=uid)
        display_scene = _build_display_scene(
            scene_data, priv_data.get("characters", []), layer2_state.get("char_states", {}), id_to_nickname, room.game_language,
            viewer_id=member.character_id,
        )

        # 솔로 중 마주친 NPC/단역도 파티 주소록에 누적
        known_characters = _merge_known_characters(
            party.known_characters, scene_data, priv_data.get("characters", []),
            {member.character_id} if member.character_id else set(),
            room.game_language,
        )
        self._room_ref(instance_id).update({
            f"parties.{party_id}.known_characters": known_characters,
            "updated_at": _now(),
        })

        self.db.collection(_COLLECTION).document(instance_id)\
            .collection("solo_scenes").document(uid).set({
                "uid": uid,
                "party_id": party_id,
                "scene": scene_data,
                "display_scene": display_scene,
                "updated_at": _now(),
            })

        _record_play_turns(self.db, [uid])
        self.monitor.record_shared_usage([uid], RequestType.GAME_NEXT, ai_cost_krw)
        timer.mark("commit")
        timing = timer.fields()
        logger.info(
            f"solo turn timing: {PhaseTimer.render(timing)}",
            extra={
                "instanceId": instance_id,
                "partyId": party_id,
                "turnMode": "multi",
                "partyMode": "solo",
                **rag_fields(layer2_state.get("free_play", False)),
                **timing,
            },
        )
        return {**scene_data, "display_scene": display_scene, "is_solo": True, "coin_balance": coin_balance}

    async def _maybe_trigger_sync(self, instance_id: str, party_id: str) -> dict:
        """동기 모드: 모든 active actor 큐 적재 완료 시 일괄 처리.
        큐 점유(트랜잭션)까지만 동기로 처리하고, 실제 AI 생성/커밋은 백그라운드로
        넘겨 이 호출이 Cloud Run 요청 timeout에 걸리지 않게 한다. 결과는 각
        파티원에게 Room SSE 스트림(방 문서 + display_scene 서브컬렉션 watch)으로
        전달된다."""
        timer = PhaseTimer()
        room = self._get_room(instance_id)

        # 활성 파티 (솔로 제외 — 솔로는 별도 처리)
        active_party_ids = {
            pid for pid, p in room.parties.items()
            if any(m.status == MemberStatus.ACTIVE for m in p.members.values())
        }
        # 모든 활성 파티가 큐에 적재됐는지 트랜잭션으로 원자적 확인·점유한다.
        # 동시 요청이 같은 턴을 중복 처리하는 레이스를 방지한다.
        queue = _claim_sync_queue(self.db.transaction(), self._room_ref(instance_id), active_party_ids)
        if queue is None:
            return {"waiting": True, "message": "다른 파티의 행동을 기다리는 중..."}

        async def _generate_and_commit() -> None:
            pub_data, priv_data = load_content(self.db, room.content_id)
            layer2_state = _load_layer2(self.db, instance_id, room)
            timer.mark("prepare")

            # 스냅샷 기준 모든 파티 씬 병렬 생성
            import copy
            snapshot = copy.deepcopy(layer2_state)

            async def gen_one(item: dict):
                pid = item["actor_id"]
                party = room.parties.get(pid)
                members_actions = item.get("members_actions", [])
                # 파티 전원 차감을 AI 호출과 겹쳐 돌리고, 씬 커밋 직전에 확정한다.
                # (한 명이라도 잔액이 부족하면 이미 차감된 멤버까지 되돌리고 파티 턴을 실패 처리)
                charge_task = asyncio.create_task(asyncio.to_thread(
                    _charge_party_members, self.db, members_actions, room.content_id,
                    snapshot.get("free_play", False),
                ))
                charges: dict[str, dict] = {}

                async def _settle() -> dict[str, int]:
                    nonlocal charges
                    charges = await charge_task
                    return {u: c["balance"] for u, c in charges.items()}

                try:
                    result = await self._generate_party_scene(
                        instance_id=instance_id,
                        party_id=pid,
                        content_id=room.content_id,
                        pub_data=pub_data,
                        priv_data=priv_data,
                        layer2_state=copy.deepcopy(snapshot),
                        members_actions=members_actions,
                        room=room,
                        settle_charge=_settle,
                    )
                    return pid, party, result, None, charges
                except Exception as e:
                    # 씬 생성이 차감 확정 전에 실패했다면 여기서 확정해 환불 대상으로 넘긴다
                    # (안 그러면 차감만 되고 환불되지 않는다).
                    if not charges:
                        try:
                            charges = await charge_task
                        except Exception as charge_err:
                            # _charge_party_members가 이미 되돌렸으므로 charges는
                            # 비워서 넘긴다(이중 환불 방지). AppError만 잡으면
                            # Firestore 오류가 새어나가 파티가 고착된다.
                            return pid, party, None, charge_err, {}
                    return pid, party, None, e, charges

            results = await asyncio.gather(*[gen_one(item) for item in queue if item["actor_type"] == "party"])
            timer.mark("generate")

            # 큐 순서대로 state_changes 순차 반영
            for pid, party, result, err, charges in results:
                if err or result is None:
                    logger.error(f"Failed to generate scene for party {pid}: {err}", exc_info=err)
                    # 실패 파티: 차감 코인 환불(동기) + 제출 플래그/타이머 복구(고착 방지)
                    is_coin_error = getattr(err, "code", None) == "INSUFFICIENT_COIN_BALANCE"
                    refunded = _refund_party_members(self.db, charges, room.content_id)
                    if is_coin_error and party:
                        # 차감 자체가 실패한 경우엔 환불 tx가 없으므로 현재 잔액을 조회해 알린다.
                        refunded = {
                            member_uid: balance
                            for member_uid in party.members
                            if (balance := _coin_balance(self.db, member_uid)) is not None
                        }
                    # 이전 씬 그대로 복원 (에러 화면 대신 직전 씬 유지, 재시도 가능)
                    fail_update: dict = {
                        f"parties.{pid}.current_scene": (party.current_scene if party else None) or {"status": SceneStatus.ERROR.value},
                        f"parties.{pid}.timer_state": {
                            "is_paused": False, "turn_started_at": _now(),
                            "elapsed_before_pause": 0.0, "paused_at": None,
                        },
                    }
                    if party:
                        for member_uid in party.members:
                            fail_update[f"parties.{pid}.members.{member_uid}.action_submitted"] = False
                            fail_update[f"parties.{pid}.members.{member_uid}.submitted_action"] = None
                    _commit_room_and_display_scenes(
                        self.db, instance_id, fail_update, pid,
                        {
                            member_uid: _load_display_scene(self.db, instance_id, member_uid) or {"status": SceneStatus.ERROR.value}
                            for member_uid in party.members
                        } if party else None,
                    )
                    if party:
                        _send_scene_push(
                            self.db, instance_id, party, pub_data.get("title", ""),
                            body="코인이 부족합니다." if is_coin_error else "씬 생성에 실패했습니다. 다시 시도해 주세요.",
                            notif_type="scene_error",
                            coin_balances=refunded,
                        )
                    continue
                sc = result.get("state_changes", {})
                if sc:
                    _q_item = next((item for item in queue if item["actor_id"] == pid), None)
                    _p_char_ids = [
                        ma.get("character_id") for ma in (_q_item.get("members_actions", []) if _q_item else [])
                        if ma.get("character_id")
                    ]
                    self.story_manager.apply_state_changes(
                        layer2_state, sc,
                        events=priv_data.get("events", []),
                        characters=priv_data.get("characters", []),
                        player_character_ids=_p_char_ids or None,
                    )

            # 멀티 자유 플레이 전환/복귀
            ws = layer2_state.get("world_state", {})
            if layer2_state.get("free_play", False):
                if ws.get("active_event_ids"):
                    layer2_state["free_play"] = False
            else:
                if (
                    not ws.get("active_event_ids")
                    and not ws.get("possible_event_ids")
                    and bool(ws.get("finished_event_ids"))
                ):
                    layer2_state["free_play"] = True

            # 턴 카운트 + 히스토리 + 파티별 씬/타이머/멤버 초기화
            turn = layer2_state.get("turn_count", 0) + 1
            layer2_state["turn_count"] = turn
            history = layer2_state.get("choices_history", [])
            now2 = _now()
            # turn_queue는 _claim_sync_queue에서 이미 비웠으므로 재차 비우지 않는다.
            # (처리 중 적재된 다음 턴 항목 보존)
            update_payload: dict = {"layer2_state": _persistable_layer2(layer2_state), "updated_at": now2}

            _history_seq = 0
            for pid, party, result, err, _charges in results:
                if result is None:
                    continue
                scene = result["scene"]
                choice_text = " / ".join(
                    f"{a.get('character_id', '')}: {a.get('choice_text') or ''}" if a.get("character_id") else (a.get("choice_text") or "")
                    for a in next(
                        (item["members_actions"] for item in queue if item["actor_id"] == pid), []
                    )
                )
                history_entry = _save_turn_history(
                    self.db, instance_id, actor_id=pid, turn=turn, scene=scene,
                    choice_text=choice_text, seq_index=_history_seq,
                )
                history.append(history_entry)
                # 동기 모드는 한 turn에 파티 수만큼 항목이 동시에 쌓이므로 파티별 순번을 부여해 저장
                _history_seq += 1
                vote_expiry_updates = self._compute_vote_expiry_updates(party, turn, pid)
                update_payload.update({
                    f"parties.{pid}.turn_count": turn,
                    f"parties.{pid}.consecutive_no_response": 0,
                    f"parties.{pid}.timer_state": {
                        "is_paused": False, "turn_started_at": now2,
                        "elapsed_before_pause": 0.0, "paused_at": None,
                    },
                    **vote_expiry_updates,
                })
                for member_uid in party.members:
                    update_payload[f"parties.{pid}.members.{member_uid}.action_submitted"] = False
                    update_payload[f"parties.{pid}.members.{member_uid}.submitted_action"] = None

            layer2_state["choices_history"] = history[-20:]
            update_payload["layer2_state"] = _persistable_layer2(layer2_state)
            self._room_ref(instance_id).update(update_payload)

            content_title = pub_data.get("title", "")
            for pid, party, result, err, _charges in results:
                if result is not None:
                    _record_play_turns(self.db, list(_charges.keys()))
                    # 파티당 AI 호출 1건, 코인을 낸 멤버 전원이 한도 1건씩 소비.
                    self.monitor.record_shared_usage(
                        list(_charges.keys()), RequestType.GAME_NEXT,
                        result.get("ai_cost_krw", 0.0),
                    )
                    _send_scene_push(self.db, instance_id, party, content_title)
            timer.mark("commit")
            timing = timer.fields()
            logger.info(
                f"sync turn timing: {PhaseTimer.render(timing)}",
                extra={
                    "instanceId": instance_id,
                    "turnMode": "multi",
                    "partyMode": "sync",
                    # 동기 모드는 한 턴에 파티 수만큼 AI를 동시 호출한다.
                    # generate 편차를 읽으려면 동시 호출 수가 함께 있어야 한다.
                    "partyCount": len(results),
                    # 생성에 실제로 쓰인 스냅숏 기준(파티마다 같은 값이다)
                    **rag_fields(snapshot.get("free_play", False)),
                    **timing,
                },
            )

        task = asyncio.create_task(_generate_and_commit())
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)

        return {"waiting": False, "queued": True, "message": "처리 중입니다..."}

    # ── 타임아웃 처리 ─────────────────────────────────────────

    async def process_timeout(self, uid: str, instance_id: str, party_id: str) -> dict:
        room = self._get_room(instance_id)
        if room.status != InstanceStatus.ACTIVE:
            return {"skipped": True}
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]

        # 제출한 멤버가 있으면 처리
        submitted = [m for m in party.members.values() if m.action_submitted]
        if submitted:
            if room.game_mode == "async":
                first = submitted[0]
                action = first.submitted_action or {}
                req = ActionSubmitRequest(**action)
                choice_text = _resolve_choice_text(req, party.current_scene)
                return await self._process_async_turn(
                    first.uid, instance_id, party_id, room, choice_text,
                    _is_custom_action(req))

            # 턴제: 제출된 행동으로 큐 적재 후 턴 처리
            members_actions = []
            for m in party.members.values():
                if m.status != MemberStatus.ACTIVE:
                    continue
                if m.action_submitted and m.submitted_action:
                    req = ActionSubmitRequest(**m.submitted_action)
                    ct = _resolve_choice_text(req, party.current_scene)
                    mc = _is_custom_action(req)
                else:
                    ct = None
                    mc = False
                members_actions.append({
                    "uid": m.uid,
                    "character_id": m.character_id,
                    "choice_text": ct,
                    "is_custom": mc,
                })

            missed = party.consecutive_no_response
            if missed > 0:
                _, priv2 = load_content(self.db, room.content_id)
                tc = priv2.get("timeout_change", "none")
                if tc != "none":
                    hint = f"[{missed}턴 경과: {tc} 수준의 세계 변화 적용]"
                    members_actions.append({"uid": "", "character_id": None, "choice_text": hint})

            _enqueue(self._room_ref(instance_id), {
                "actor_id": party_id,
                "actor_type": "party",
                "submitted_at": _now().isoformat(),
                "members_actions": members_actions,
            })
            return await self._maybe_trigger_sync(instance_id, party_id)

        # 전원 미응답 — 카운트 증가, 임계값 도달 시 일시정지
        new_count = party.consecutive_no_response + 1
        _, priv = load_content(self.db, room.content_id)
        content_tc = priv.get("timeout_change", "none")
        pause_threshold = {"none": 0, "minor": 1, "moderate": 2, "drastic": 3}.get(content_tc, 0)

        now = _now()
        if pause_threshold > 0 and new_count >= pause_threshold:
            self._room_ref(instance_id).update({
                f"parties.{party_id}.consecutive_no_response": new_count,
                f"parties.{party_id}.status": "paused",
                f"parties.{party_id}.timer_state.is_paused": True,
                f"parties.{party_id}.timer_state.paused_at": now,
                "updated_at": now,
            })
            return {"consecutive_no_response": new_count, "paused": True}

        self._room_ref(instance_id).update({
            f"parties.{party_id}.consecutive_no_response": new_count,
            f"parties.{party_id}.timer_state": {
                "is_paused": False,
                "turn_started_at": now,
                "elapsed_before_pause": 0.0,
                "paused_at": None,
            },
            "updated_at": now,
        })
        return {"consecutive_no_response": new_count}

    # ── 투표 ─────────────────────────────────────────────────

    def propose_expel(self, proposer_uid: str, target_uid: str, instance_id: str, party_id: str) -> dict:
        room = self._get_room(instance_id)
        if not room.allow_party_change:
            raise AppError("PARTY_CHANGE_NOT_ALLOWED_IN_ROOM")
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if proposer_uid not in party.members:
            raise AppPermissionError("NOT_IN_THIS_PARTY")
        # 추방 발의는 파티 리더(가장 먼저 합류한 활성 멤버)만 가능
        if proposer_uid != _party_leader_uid(party):
            raise AppPermissionError("PARTY_LEADER_ONLY_CAN_PROPOSE_VOTE")
        if target_uid not in party.members:
            raise AppError("TARGET_NOT_IN_PARTY")

        # 동일 대상 진행 중 투표 체크
        for v in party.active_votes.values():
            if v.type == VoteType.EXPEL and v.target_uid == target_uid and v.status == VoteStatus.PENDING:
                raise AppError("VOTE_ALREADY_IN_PROGRESS")

        vote_id = str(uuid.uuid4())[:8]
        active_members = [
            m for m in party.members.values()
            if m.status in (MemberStatus.ACTIVE, MemberStatus.SOLO) and m.uid != target_uid
        ]
        responses: dict[str, str] = {proposer_uid: VoteResponse.AGREE.value}
        for m in active_members:
            if m.uid != proposer_uid:
                responses[m.uid] = VoteResponse.PENDING.value

        self._room_ref(instance_id).update({
            f"parties.{party_id}.active_votes.{vote_id}": {
                "vote_id": vote_id,
                "type": VoteType.EXPEL.value,
                "target_uid": target_uid,
                "proposer_uid": proposer_uid,
                "proposed_at_turn": party.turn_count,
                "responses": responses,
                "status": VoteStatus.PENDING.value,
            },
            "updated_at": _now(),
        })
        return {"vote_id": vote_id}

    def respond_to_vote(
        self, uid: str, instance_id: str, party_id: str, vote_id: str, response: VoteResponse
    ) -> dict:
        room = self._get_room(instance_id)
        if party_id not in room.parties:
            raise AppError("PARTY_NOT_FOUND")
        party = room.parties[party_id]
        if vote_id not in party.active_votes:
            raise AppError("VOTE_NOT_FOUND")
        vote = party.active_votes[vote_id]
        if vote.status != VoteStatus.PENDING:
            raise AppError("VOTE_ALREADY_RESOLVED")
        if uid not in vote.responses:
            raise AppPermissionError("NOT_ELIGIBLE_TO_VOTE")

        # 응답 업데이트
        self._room_ref(instance_id).update({
            f"parties.{party_id}.active_votes.{vote_id}.responses.{uid}": response.value,
            "updated_at": _now(),
        })

        # 재조회하여 결과 판정
        updated = self._get_room(instance_id)
        updated_party = updated.parties[party_id]
        updated_vote = updated_party.active_votes[vote_id]
        return self._evaluate_vote(updated_vote, updated_party, instance_id, party_id)

    def _evaluate_vote(
        self, vote: PartyVote, party: Party, instance_id: str, party_id: str
    ) -> dict:
        eligible = {
            uid: r for uid, r in vote.responses.items()
            if uid != vote.target_uid
        }
        pending = [uid for uid, r in eligible.items() if r == VoteResponse.PENDING]
        if pending:
            return {"status": "pending", "pending_count": len(pending)}

        agree_count = sum(1 for r in eligible.values() if r == VoteResponse.AGREE)
        reject_count = sum(1 for r in eligible.values() if r == VoteResponse.REJECT)
        total_eligible = len(eligible)

        if vote.type == VoteType.EXPEL:
            if reject_count > 0:
                result = VoteStatus.REJECTED
            elif agree_count > 0:
                result = VoteStatus.APPROVED
            else:
                result = VoteStatus.APPROVED  # 전원 기권 → APPROVED
        else:  # JOIN
            if total_eligible == 0 or agree_count > total_eligible // 2:
                result = VoteStatus.APPROVED
            else:
                result = VoteStatus.REJECTED

        now = _now()
        update_payload: dict = {
            f"parties.{party_id}.active_votes.{vote.vote_id}.status": result.value,
            "updated_at": now,
        }

        if result == VoteStatus.APPROVED:
            if vote.type == VoteType.EXPEL:
                update_payload[f"parties.{party_id}.members.{vote.target_uid}.status"] = MemberStatus.EXPELLED.value
                update_payload[f"room_players.{vote.target_uid}.party_id"] = None
            elif vote.type == VoteType.JOIN:
                update_payload[f"parties.{party_id}.members.{vote.target_uid}"] = {
                    "uid": vote.target_uid,
                    "character_id": None,
                    "status": MemberStatus.ACTIVE.value,
                    "action_submitted": False,
                    "submitted_action": None,
                }
                update_payload[f"room_players.{vote.target_uid}.party_id"] = party_id

        self._room_ref(instance_id).update(update_payload)
        return {"status": result.value, "vote_id": vote.vote_id}

    def _compute_vote_expiry_updates(self, party: Party, current_turn: int, party_id: str) -> dict:
        updates: dict = {}
        for vote_id, vote in party.active_votes.items():
            if vote.status != VoteStatus.PENDING:
                continue
            if vote.proposed_at_turn + 2 < current_turn:
                for uid, resp in vote.responses.items():
                    if resp == VoteResponse.PENDING:
                        updates[f"parties.{party_id}.active_votes.{vote_id}.responses.{uid}"] = VoteResponse.ABSTAIN.value
        return updates

    async def start_game_stream(self, uid: str, instance_id: str):
        """멀티 게임 시작 SSE 스트리밍"""
        import json as _json
        # REST 버전 호출 후 complete 패킷 전송
        try:
            result = await self.start_game(uid, instance_id)
            yield f"data: {_json.dumps({'type': 'complete', 'status': 'success', 'data': result})}\n\n"
        except Exception as e:
            yield f"data: {_json.dumps({'type': 'error', 'message': str(e)})}\n\n"

    async def submit_action_stream(
        self, uid: str, instance_id: str, party_id: str, req: ActionSubmitRequest
    ):
        """행동 제출 SSE 스트리밍"""
        import json as _json
        # REST 버전 호출 후 complete 패킷 전송
        try:
            result = await self.submit_action(uid, instance_id, party_id, req)
            yield f"data: {_json.dumps({'type': 'complete', 'status': 'success', 'data': result})}\n\n"
        except Exception as e:
            yield f"data: {_json.dumps({'type': 'error', 'message': str(e)})}\n\n"

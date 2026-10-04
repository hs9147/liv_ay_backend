"""
콘텐츠 서비스
- contents_public / contents_private 동시 관리
- 흥행 기대치 평가 (Vertex AI)
- 홈화면 노출 로직 (오늘의 기대작 / 최신 인기작)
- 별점 평가
- 키워드 검색 (제목/시노프시스 인메모리 필터)
- 콘텐츠 상태(status=draft/saved/registered/published) 관리
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import secrets
import time
import uuid
import logging

from google.cloud.firestore import Client, Increment
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.models.content import (
    ContentCreateRequest, ContentDraftRequest, ContentStatus, ContentUpdateRequest,
    EvalScore, EvalResponse,
)
from app.domains.game.services.story_manager import build_name_to_id
from app.shared.context_storage import download_context

logger = logging.getLogger(__name__)

# 홈 화면 목록 캐시 (인스턴스 메모리 TTL). 기대작/인기작은 1시간, 신작(그 외)은 10분.
# search_q(키워드 검색)가 있으면 결과가 요청마다 달라지므로 캐시하지 않는다.
_CONTENT_LIST_CACHE_TTL_FEATURED_TRENDING = 3600
_CONTENT_LIST_CACHE_TTL_DEFAULT = 600
_content_list_cache: dict[tuple, tuple[float, dict]] = {}


def _download_context_from_storage(url: str) -> str:
    """발행물 본문 읽기 — 구현은 `app.shared.context_storage` 하나다.

    studio(이관·발행 전 diff)도 같은 본문을 읽는데 도메인 경계 때문에 이 모듈을
    import할 수 없다. 각자 제 것을 두면 gs:// 파싱과 실패 처리가 갈리고, 갈린 쪽은
    조용히 빈 본문을 돌려준다."""
    return download_context(url)


# 스토리지 context는 게임 중 정적이므로 매 턴 재다운로드 대신 짧은 TTL로 캐싱한다.
_CONTEXT_CACHE: dict[str, tuple[float, str]] = {}
_CONTEXT_CACHE_TTL = 300.0
_CONTEXT_CACHE_MAX = 64


def _download_context_cached(url: str) -> str:
    """context_storage_url 기준 TTL 캐시. 동일 게임 내 반복 다운로드를 줄인다."""
    if not url:
        return ""
    import time
    now = time.monotonic()
    hit = _CONTEXT_CACHE.get(url)
    if hit and now - hit[0] < _CONTEXT_CACHE_TTL:
        return hit[1]
    ctx = _download_context_from_storage(url)
    _CONTEXT_CACHE[url] = (now, ctx)
    if len(_CONTEXT_CACHE) > _CONTEXT_CACHE_MAX:
        oldest = min(_CONTEXT_CACHE, key=lambda k: _CONTEXT_CACHE[k][0])
        _CONTEXT_CACHE.pop(oldest, None)
    return ctx


_REL_FIELDS = ("affection", "hostility", "trust", "fear")


def _filter_nonzero_relations(rels: list) -> list[dict]:
    """초기값(0)에서 변경된 관계만 남기고, 항상 dict로 정규화."""
    out = []
    for r in rels:
        d = r if isinstance(r, dict) else r.model_dump()
        if any(d.get(k, 0) != 0 for k in _REL_FIELDS):
            out.append(d)
    return out


def _localized_title(pub_data: dict, lang: str) -> str:
    """title_i18n에 lang 번역이 있으면 사용, 없으면 원본 title로 폴백."""
    return (pub_data.get("title_i18n") or {}).get(lang) or pub_data.get("title", "")


def _localized_synopsis(pub_data: dict, lang: str) -> str:
    """synopsis_i18n에 lang 번역이 있으면 사용, 없으면 원본 synopsis로 폴백."""
    return (pub_data.get("synopsis_i18n") or {}).get(lang) or pub_data.get("synopsis", "")


def _localized_genre(pub_data: dict, lang: str) -> str:
    """genre_i18n에 lang 번역이 있으면 사용, 없으면 첫 번째 값 또는 빈 문자열로 폴백."""
    g_map = pub_data.get("genre_i18n") or {}
    if not g_map:
        return ""
    return g_map.get(lang) or g_map.get("ko") or g_map.get("en") or next(iter(g_map.values()), "")


def _localized_era(pub_data: dict, lang: str) -> str:
    """era_i18n에 lang 번역이 있으면 사용, 없으면 원본 era로 폴백."""
    e_map = pub_data.get("era_i18n") or {}
    return e_map.get(lang) or pub_data.get("era", "")


def _get_tier_limits(user_data: dict) -> dict:
    plan = user_data.get("subscription_plan", "free")
    grade = user_data.get("creator_grade", {})
    grade_name = grade.get("grade", "player") if isinstance(grade, dict) else str(grade)
    is_pro = plan == "pro"
    is_pro_creator = grade_name == "pro_creator"
    is_creator = grade_name in ("creator", "pro_creator")
    # 프로 구독(pro) 또는 pro_creator 등급은 최상위 작성 한도를 동일하게 적용
    is_pro_tier = is_pro or is_pro_creator
    content_slots = 10 if is_pro_tier else (5 if is_creator else 3)
    return {
        "content_slots": content_slots,
        "context_max_length": 100_000 if is_pro_tier else (12_000 if is_creator else 5_000),
        "max_characters": 30 if is_pro_tier else (5 if is_creator else 3),
        "max_events": 100 if is_pro_tier else (12 if is_creator else 9),
    }


class CooldownError(Exception):
    def __init__(self, next_allowed_at: datetime, eval_detail: dict | None = None):
        self.next_allowed_at = next_allowed_at
        self.eval_detail = eval_detail or {}
        super().__init__(f"Re-evaluation not allowed until {next_allowed_at.isoformat()}")


class ExtractionInProgressError(AppError):
    """동일 content_id에 대해 상세 추출이 이미 진행 중일 때 재요청이 들어온 경우."""
    pass


# ── 상수 ───────────────────────────────────────────
EVAL_MIN_PUBLISH = 60
EVAL_MIN_FEATURED = 90
CREATOR_CONDITIONS = {"attendance_days": 7, "eval_score": 80, "unique_users": 10}
PRO_CREATOR_CONDITIONS = {"play_count": 100, "unique_users": 30, "rating_count": 15, "avg_rating": 3.5}
EVAL_COOLDOWN_MINUTES: dict[str, int] = {
    "user": 10,
    "creator": 3,
    "pro_user": 0,
    "pro_creator": 0,
}
FEATURED_HOURS = 24
TRENDING_EXTEND_HOURS = 24
TRENDING_MAX_DAYS = 7
TRENDING_MIN_NEW_USERS = 5
TRENDING_MIN_PLAYS = 20

# 콘텐츠 평가 결과 메시지 (ui_language별)
_EVAL_MESSAGES: dict[str, dict[str, str]] = {
    "ko": {
        "featured": "오늘의 기대작으로 등록되었습니다!",
        "published": "공개 등록되었습니다.",
        "eligible": "작품등록 가능한 점수입니다. '작품 등록'을 눌러 등록할 수 있습니다.",
        "inappropriate": "콘텐츠 적합성 검사 미통과. 비성인작에 성인 전용 내용이 포함되어 있습니다.",
        "insufficient": "점수 미달({total}점). {min_score}점 이상 필요합니다.",
    },
    "en": {
        "featured": "Registered as today's featured work!",
        "published": "Published successfully.",
        "eligible": "Your score qualifies for registration. Tap 'Register Work' to register.",
        "inappropriate": "Failed the content appropriateness check. This non-adult work contains adult-only content.",
        "insufficient": "Score below threshold ({total} pts). {min_score}+ points required.",
    },
    "ja": {
        "featured": "本日の期待作として登録されました！",
        "published": "公開登録されました。",
        "eligible": "作品登録が可能なスコアです。「作品登録」を押して登録できます。",
        "inappropriate": "コンテンツ適合性検査に不合格。非成人向け作品に成人向け限定の内容が含まれています。",
        "insufficient": "スコア未達（{total}点）。{min_score}点以上が必要です。",
    },
    "zh": {
        "featured": "已被评为今日期待作品！",
        "published": "已公开注册。",
        "eligible": "分数已达到注册标准，点击“作品注册”即可注册。",
        "inappropriate": "内容合规性检测未通过。非成人向作品中包含成人专属内容。",
        "insufficient": "分数不足（{total}分）。需要{min_score}分以上。",
    },
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_content_id() -> str:
    return f"cnt_{uuid.uuid4().hex[:12]}"


def _new_char_id() -> str:
    return f"char_{uuid.uuid4().hex[:8]}"


# 추출 백그라운드 태스크가 인스턴스 재기동 등으로 소실됐을 때 is_extracting이
# 영구히 남지 않도록, 마지막 진행 이벤트로부터 이 시간이 지나면 유효하지 않은
# 플래그로 간주한다.
_EXTRACTION_STALE_MINUTES = 10


def _is_extraction_stale(pub_data: dict) -> bool:
    last_progress = pub_data.get("extraction_last_progress_at")
    if not isinstance(last_progress, datetime):
        return True
    return _now() - last_progress > timedelta(minutes=_EXTRACTION_STALE_MINUTES)


def _resolve_character_bgm_keys(audio_settings: dict | None, characters: list[dict]) -> dict:
    """`character_bgm`의 키를 character_id로 맞춘다.

    런타임(`_compute_bgm_hint`)은 character_id로 조회하는데, 작성 화면은 **새 작품일 때
    아직 그 id가 없어 이름을 키로 보낸다**(앱 UGC는 `characterId ?? name`, 스튜디오 발행은
    인물 이름). 그대로 저장하면 인물별 BGM이 조용히 울리지 않는다 — 오류도 나지 않아
    작가는 왜 안 나오는지 알 방법이 없다.

    이름 → id 해소는 관계·트리거가 이미 하는 일이고, 같은 `build_name_to_id`를 쓴다.
    이미 id인 키는 그대로 두고, 이름이 겹치면 해소하지 않는다 — 엉뚱한 인물에 붙이느니
    울리지 않는 편이 낫다.
    """
    settings = dict(audio_settings or {})
    char_bgm = settings.get("character_bgm")
    if not isinstance(char_bgm, dict) or not char_bgm:
        return settings
    known_ids = {c.get("character_id") for c in characters}
    name_to_id = build_name_to_id(characters)
    settings["character_bgm"] = {
        (key if key in known_ids else name_to_id.get(key, key)): tracks
        for key, tracks in char_bgm.items()
    }
    return settings


def _resolve_trigger_char_ids(events: list[dict], name_to_id: dict[str, str]) -> None:
    """이벤트 triggers의 캐릭터 이름 참조(required/forbidden_characters,
    character_states, character_relations)를 character_id로 변환 (in-place).
    이름이 비어있으면(anyone 조건) 그대로 두고, 해소되지 않는 이름은 조건 자체를 제거한다."""
    for ev in events:
        triggers = ev.get("triggers") or {}
        for key in ("required_characters", "forbidden_characters"):
            triggers[key] = [name_to_id[n] for n in (triggers.get(key) or []) if n in name_to_id]

        new_states = []
        for cs in (triggers.get("character_states") or []):
            name = cs.get("character_name", "")
            if not name:
                new_states.append(cs)
            elif name in name_to_id:
                new_states.append({**cs, "character_name": name_to_id[name]})
        triggers["character_states"] = new_states

        new_relations = []
        for cr in (triggers.get("character_relations") or []):
            ca, cb = cr.get("char_a", ""), cr.get("char_b", "")
            if not ca or not cb:
                new_relations.append(cr)
            elif ca in name_to_id and cb in name_to_id:
                new_relations.append({**cr, "char_a": name_to_id[ca], "char_b": name_to_id[cb]})
        triggers["character_relations"] = new_relations





def _to_extracted_event_dict(e: dict) -> dict:
    socc = e.get("second_occurrence_condition") or {}
    focc = e.get("first_occurrence_condition") or {}
    return {
        "event_id": e["event_id"],
        "name": e["name"],
        "description": e.get("summary", ""),
        "priority": e.get("priority", 1),
        "allow_repeat": False,
        "scene_ids": e.get("scene_ids", []),
        "stage_range": e.get("stage_range", []),
        "scene_stages": e.get("scene_stages", {}),
        "first_occurrence_condition": focc or None,
        "triggers": {
            "current_time": focc.get("time") or None,
            "event_stages": socc.get("event_stages", []),
            "event_results": socc.get("event_results", []),
            "required_characters": e.get("trigger_required_characters") or e.get("required_characters") or [],
            "forbidden_characters": e.get("forbidden_characters", []),
            "character_locations": e.get("character_locations", []),
            "character_states": e.get("character_states", []),
            "character_relations": e.get("character_relations", []),
        },
        "world_state": e.get("world_state") or {},
        "completion_effects": e.get("completion_effects") or {},
    }

def _to_extracted_character_dict(c: dict, existing_chars_by_name: dict[str, dict]) -> dict:
    s = c.get("static") or {}
    b = c.get("behavioral") or {}
    name = c.get("name", "") or s.get("name", "")
    existing = existing_chars_by_name.get(name)
    char_id = (existing or {}).get("character_id") or _new_char_id()
    existing_static = (existing or {}).get("static") or {}
    return {
        "character_id": char_id,
        "static": {
            "name": name,
            "name_i18n": s.get("name_i18n", {}) or c.get("name_i18n", {}),
            "intro": s.get("intro") or "",
            "titles": c.get("titles", []),
            "gender": s.get("gender") or "unknown",
            "age": s.get("age"),
            "age_group": s.get("age_group"),
            "voice_profile": {"tone": s["voice_tone"], "pitch": 0.0, "speed": 1.0} if s.get("voice_tone") else None,
            "personality": s.get("personality", ""),
            "job": s.get("job", ""),
            "appearance": s.get("appearance", ""),
            "face": s.get("face", ""),
            "body_type": s.get("body_type", ""),
            "skin_tone": s.get("skin_tone", ""),
            "atmosphere": s.get("atmosphere", ""),
            "speech_style": s.get("speech_style", ""),
            "talent": s.get("talent", ""),
            "secret": s.get("secret", ""),
            "hidden": s.get("hidden", ""),
            "forbidden": s.get("forbidden", ""),
            "race": s.get("race", ""),
            "base_image_url": s.get("base_image_url") or existing_static.get("base_image_url"),
            "closeup_image_url": s.get("closeup_image_url") or existing_static.get("closeup_image_url"),
            "required_appearance": False,
            "is_playable": True,
        },
        "behavioral": {
            "background": b.get("background", ""),
            "values": b.get("values", ""),
            "restrictions": b.get("restrictions", ""),
            "desires": b.get("desires", ""),
            "abilities": b.get("abilities", ""),
            "trauma": b.get("trauma", ""),
        },
        "initial_state": {
            "region": s.get("initial_region") or "",
            "place": s.get("initial_place") or "",
        },
        "is_protagonist": bool(c.get("is_protagonist", False)),
    }

def _build_extracted_scenes_meta(raw_scenes: list) -> list[dict]:
    return [
        {
            "scene_id": s.scene_id if hasattr(s, "scene_id") else s.get("scene_id"),
            "event_id": s.event_id if hasattr(s, "event_id") else s.get("event_id"),
            "event_stage": s.event_stage if hasattr(s, "event_stage") else s.get("event_stage", 0.0),
            "summary": s.summary if hasattr(s, "summary") else s.get("summary", ""),
            "characters": s.characters if hasattr(s, "characters") else s.get("characters", []),
            "canonical_characters": s.canonical_characters if hasattr(s, "canonical_characters") else s.get("canonical_characters", []),
            "character_titles": s.character_titles if hasattr(s, "character_titles") else s.get("character_titles", {}),
            "offset": s.offset if hasattr(s, "offset") else s.get("offset", 0),
            "size": s.size if hasattr(s, "size") else s.get("size", 0),
        }
        for s in raw_scenes
    ]

def _normalize_extracted_event_triggers(events: list[dict], scenes_meta: list[dict], characters: list[dict]) -> None:
    # ── 트리거 캐릭터 참조 정규화 ────────────────────────────────────────
    # 트리거의 character_name/char_a/char_b는 호칭(alias)일 수 있으므로
    # _resolve()로 정규화된 실명으로 통일한다. (active_chars 등 이름 기반
    # 컨텍스트와 일관성을 유지하기 위해 id로는 변환하지 않음)

    # 이름 → char_id (충돌 없는 이름만 포함)
    _name_to_id = build_name_to_id(characters)
    _id_to_name = {c["character_id"]: (c.get("static") or {}).get("name", "") for c in characters}

    # (alias, scene_id) → char_id 통합 인덱스 구성
    _title_scene_to_id: dict[tuple[str, str], str] = {}
    _scene_char_ids: dict[str, set[str]] = {}

    for scene in scenes_meta:
        sid = scene["scene_id"]
        ids_in_scene: set[str] = set()

        # canonical_characters 등록
        for cname in (scene.get("canonical_characters") or []):
            cid = _name_to_id.get(cname) or None
            if cid:
                _title_scene_to_id[(cname, sid)] = cid
                ids_in_scene.add(cid)

        # character_titles 등록 (호칭 → char_id)
        for cname, titles in (scene.get("character_titles") or {}).items():
            cid = _name_to_id.get(cname) or None
            if cid:
                for title in (titles or []):
                    _title_scene_to_id[(title, sid)] = cid

        _scene_char_ids[sid] = ids_in_scene

    # alias → char_id 해소 함수
    # 우선순위: ① 두 캐릭터 모두 등장한 씬 → ② 이벤트 씬 순회
    def _resolve(alias: str, event_scene_ids: list, other_id: str | None) -> str | None:
        if other_id:
            for sid in event_scene_ids:
                if other_id in _scene_char_ids.get(sid, set()):
                    cid = _title_scene_to_id.get((alias, sid))
                    if cid:
                        return cid
        for sid in event_scene_ids:
            cid = _title_scene_to_id.get((alias, sid))
            if cid:
                return cid
        return None

    def _canonical(alias: str, event_scene_ids: list, other_id: str | None) -> tuple[str, str | None]:
        """alias를 정규화된 실명으로 변환. 해소 실패(또는 실명 없음) 시 원본 alias를 유지한다."""
        cid = _resolve(alias, event_scene_ids, other_id)
        return (_id_to_name.get(cid) or alias, cid) if cid else (alias, None)

    for ev in events:
        ev_scene_ids: list[str] = ev.get("scene_ids", [])
        triggers = ev.get("triggers") or {}

        new_states = []
        for cond in triggers.get("character_states", []):
            alias = cond.get("character_name", "")
            if not alias:
                new_states.append(cond)
                continue
            _, cid = _canonical(alias, ev_scene_ids, None)
            cid = cid or _name_to_id.get(alias)
            if cid:
                cond["character_name"] = cid
                new_states.append(cond)
        triggers["character_states"] = new_states

        new_relations = []
        for rel in triggers.get("character_relations", []):
            ca_alias = rel.get("char_a", "")
            cb_alias = rel.get("char_b", "")
            if not (ca_alias and cb_alias):
                new_relations.append(rel)
                continue
            _, a_id = _canonical(ca_alias, ev_scene_ids, None)
            _, b_id = _canonical(cb_alias, ev_scene_ids, a_id)
            if not a_id and b_id:
                _, a_id = _canonical(ca_alias, ev_scene_ids, b_id)
            a_id = a_id or _name_to_id.get(ca_alias)
            b_id = b_id or _name_to_id.get(cb_alias)
            if a_id and b_id:
                rel["char_a"], rel["char_b"] = a_id, b_id
                new_relations.append(rel)
        triggers["character_relations"] = new_relations

        for key in ("required_characters", "forbidden_characters"):
            ids = []
            for alias in triggers.get(key, []):
                cid = _resolve(alias, ev_scene_ids, None) or _name_to_id.get(alias)
                if cid:
                    ids.append(cid)
            triggers[key] = ids


class ContentService:
    def __init__(self, db: Client):
        self.db = db

    def _pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    def _priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _expire_removed_character_media(
        self, uid: str, content_id: str, removed_char_ids: set[str],
    ) -> None:
        """제거된 캐릭터의 사용 중(expires_at=None) media_library 항목에 14일 만료 설정."""
        if not removed_char_ids:
            return
        deadline = _now() + timedelta(days=14)
        for char_id in removed_char_ids:
            docs = (
                self.db.collection("media_library")
                .where(filter=FieldFilter("uid", "==", uid))
                .where(filter=FieldFilter("content_id", "==", content_id))
                .where(filter=FieldFilter("character_id", "==", char_id))
                .where(filter=FieldFilter("type", "==", "character"))
                .where(filter=FieldFilter("expires_at", "==", None))
                .stream()
            )
            for doc in docs:
                doc.reference.update({"expires_at": deadline})

    def _enforce_content_slot_limit(self, author_uid: str, limit: int) -> None:
        existing_docs = (
            self.db.collection("contents_public")
            .where(filter=FieldFilter("author_uid", "==", author_uid))
            .where(filter=FieldFilter("is_deleted", "==", False))
            .get()
        )
        if len(existing_docs) >= limit:
            raise AppError("CONTENT_SLOT_LIMIT_REACHED", limit=limit)

    def _build_characters_private(
        self,
        characters: list,
        existing_characters: Optional[list[dict]] = None,
    ) -> tuple[list[dict], list[str]]:
        existing_by_name = {}
        for char in existing_characters or []:
            static = char.get("static") or {}
            name = static.get("name")
            if name:
                existing_by_name[name] = char

        characters_with_ids = []
        char_ids = []

        for char_req in characters:
            static_data = char_req.static.model_dump(mode="json")
            behavioral_data = char_req.behavioral.model_dump(mode="json")
            name = static_data.get("name")
            existing = existing_by_name.pop(name, None) if name else None

            char_id = (existing or {}).get("character_id") or _new_char_id()
            existing_static = (existing or {}).get("static") or {}
            if not static_data.get("base_image_url") and existing_static.get("base_image_url"):
                static_data["base_image_url"] = existing_static["base_image_url"]
            if not static_data.get("closeup_image_url") and existing_static.get("closeup_image_url"):
                static_data["closeup_image_url"] = existing_static["closeup_image_url"]

            char_ids.append(char_id)
            characters_with_ids.append({
                "character_id": char_id,
                "static": static_data,
                "behavioral": behavioral_data,
                "relationships": char_req.relationships,
                "is_protagonist": char_req.is_protagonist,
            })

        return characters_with_ids, char_ids

    def _build_draft_characters_private(
        self,
        characters: list,
        existing_characters: Optional[list[dict]] = None,
    ) -> tuple[list[dict], list[str]]:
        existing_by_name = {}
        for char in existing_characters or []:
            static = char.get("static") or {}
            name = static.get("name")
            if name:
                existing_by_name[name] = char

        characters_with_ids = []
        char_ids = []
        for char in characters or []:
            if not isinstance(char, dict):
                continue
            static = char.get("static") or {}
            name = static.get("name")
            existing = existing_by_name.get(name) if name else None
            char_id = char.get("character_id") or (existing or {}).get("character_id") or _new_char_id()

            if (
                isinstance(static, dict)
                and not static.get("base_image_url")
                and ((existing or {}).get("static") or {}).get("base_image_url")
            ):
                static = {**static, "base_image_url": existing["static"]["base_image_url"]}
                char = {**char, "static": static}
            if (
                isinstance(static, dict)
                and not static.get("closeup_image_url")
                and ((existing or {}).get("static") or {}).get("closeup_image_url")
            ):
                static = {**static, "closeup_image_url": existing["static"]["closeup_image_url"]}
                char = {**char, "static": static}

            characters_with_ids.append({**char, "character_id": char_id})
            char_ids.append(char_id)

        return characters_with_ids, char_ids

    # ── 생성 ───────────────────────────────────────────
    def create_content(self, author_uid: str, req: ContentCreateRequest, user_data: Optional[dict] = None) -> str:
        limits = _get_tier_limits(user_data or {})
        existing_pub_data = {}
        existing_priv_data = {}

        if req.content_id:
            content_id = req.content_id
            pub = self._pub_ref(content_id).get()
            if not pub.exists:
                raise AppError("CONTENT_NOT_FOUND")
            existing_pub_data = pub.to_dict()
            if existing_pub_data.get("author_uid") != author_uid:
                raise AppPermissionError("ACCESS_DENIED")
            if existing_pub_data.get("is_deleted"):
                raise AppError("CONTENT_HIDDEN")
            existing_priv_data = self._priv_ref(content_id).get().to_dict() or {}
        else:
            self._enforce_content_slot_limit(author_uid, limits["content_slots"])
            content_id = _new_content_id()

        if len(req.context) > limits["context_max_length"]:
            raise AppError("CONTEXT_TOO_LONG", max_length=limits["context_max_length"])
        if len(req.characters) > limits["max_characters"]:
            raise AppError("TOO_MANY_CHARACTERS", max_characters=limits["max_characters"])
        if len(req.events) > limits["max_events"]:
            raise AppError("TOO_MANY_EVENTS", max_events=limits["max_events"])

        now = _now()

        context_storage_url = self._upload_context_to_storage(
            f"contents/{author_uid}/{content_id}/context.txt", req.context
        ) if req.context else ""

        characters_with_ids, char_ids = self._build_characters_private(
            req.characters,
            existing_characters=existing_priv_data.get("characters", []),
        )
        events_data = [e.model_dump() for e in req.events]
        _resolve_trigger_char_ids(events_data, build_name_to_id(characters_with_ids))

        pub_data = {
            "content_id": content_id,
            "author_uid": author_uid,
            "author_nickname": (user_data or {}).get("nickname", ""),
            "title": req.title,
            "synopsis": req.synopsis,
            "background_description": req.background.description,
            "era": req.background.era,
            "status": ContentStatus.SAVED.value,
            "thumbnail_url": existing_pub_data.get("thumbnail_url"),
            "eval_score": 0,
            "avg_rating": existing_pub_data.get("avg_rating", 0.0),
            "rating_count": existing_pub_data.get("rating_count", 0),
            "play_count": existing_pub_data.get("play_count", 0),
            "unique_user_count": existing_pub_data.get("unique_user_count", 0),
            "is_published": False,
            "is_adult": req.is_adult,
            "max_players": req.max_players,
            "is_deleted": False,
            "is_featured": False,
            "featured_until": None,
            "is_trending": False,
            "trending_until": None,
            "created_at": existing_pub_data.get("created_at", now),
            "updated_at": now,
        }
        batch = self.db.batch()
        if existing_pub_data:
            batch.update(self._pub_ref(content_id), pub_data)
        else:
            batch.set(self._pub_ref(content_id), pub_data)

        priv_data = {
            "content_id": content_id,
            "author_uid": author_uid,
            "context_storage_url": context_storage_url,
            "characters": characters_with_ids,
            "character_ids": char_ids,
            "background": req.background.model_dump(mode="json"),
            "initial_relations": _filter_nonzero_relations(req.initial_relations),
            "events": events_data,
            "audio_settings": _resolve_character_bgm_keys(req.audio_settings, characters_with_ids),
            "eval_detail": None,
            "revenue_rate": existing_priv_data.get("revenue_rate", 5),
            "viral_reward_granted": existing_priv_data.get("viral_reward_granted", False),
            "total_coin_consumed": existing_priv_data.get("total_coin_consumed", 0),
            "total_revenue_coin": existing_priv_data.get("total_revenue_coin", 0),
            "max_players": req.max_players,
            "game_mode": req.game_mode.value if hasattr(req.game_mode, 'value') else req.game_mode,
            "conflict_resolution": req.conflict_resolution.value if hasattr(req.conflict_resolution, 'value') else req.conflict_resolution,
            "turn_time_limit": req.turn_time_limit,
            "timeout_change": req.timeout_change.value if hasattr(req.timeout_change, 'value') else req.timeout_change,
            "game_rules": req.game_rules,
            "allow_late_join": req.allow_late_join,
            "party_size_limit": req.party_size_limit,
            "allow_party_change": req.allow_party_change,
            "character_selection": req.character_selection.value if hasattr(req.character_selection, 'value') else req.character_selection,
            "character_selection_public": req.character_selection_public,
            "individual_activity_allowed": req.individual_activity_allowed,
            "temp_solo_allowed": req.temp_solo_allowed,
            "scenes": req.scenes,
            "created_at": existing_priv_data.get("created_at", now),
            "updated_at": now,
        }
        if existing_priv_data:
            batch.update(self._priv_ref(content_id), priv_data)
        else:
            batch.set(self._priv_ref(content_id), priv_data)
        batch.commit()

        logger.info(f"Content created: {content_id} by {author_uid}")
        return content_id

    def prepare_extraction(
        self,
        uid: str,
        title: str,
        synopsis: str,
        context: str,
        content_id: Optional[str] = None,
        user_data: Optional[dict] = None,
    ) -> tuple[str, str]:
        """추출 전 content_id 확보 + context GCS 업로드 + Firestore 초기 저장.
        반환: (content_id, context_url)
        """
        now = _now()
        limits = _get_tier_limits(user_data or {})

        is_new = content_id is None
        if content_id:
            pub_doc = self._pub_ref(content_id).get()
            if not pub_doc.exists:
                raise AppError("CONTENT_NOT_FOUND")
            existing_pub = pub_doc.to_dict() or {}
            if existing_pub.get("author_uid") != uid:
                raise AppPermissionError("ACCESS_DENIED")
            if existing_pub.get("is_extracting") and not _is_extraction_stale(existing_pub):
                raise ExtractionInProgressError("EXTRACTION_ALREADY_IN_PROGRESS")
        else:
            self._enforce_content_slot_limit(uid, limits["content_slots"])
            content_id = _new_content_id()

        context_url = self._upload_context_to_storage(
            f"contents/{uid}/{content_id}/context.txt", context
        )
        if not context_url:
            raise RuntimeError("Failed to upload context to GCS.")

        pub_fields: dict = {
            "content_id": content_id,
            "author_uid": uid,
            "author_nickname": (user_data or {}).get("nickname", ""),
            "title": title or "",
            "synopsis": synopsis or "",
            "status": ContentStatus.DRAFT.value,
            "extraction_cancel_requested": False,
            "updated_at": now,
        }
        if is_new:
            pub_fields.update({
                "eval_score": 0,
                "is_published": False,
                "is_adult": False,
                "is_deleted": False,
                "is_featured": False,
                "is_trending": False,
            })

        batch = self.db.batch()
        batch.set(self._pub_ref(content_id), pub_fields, merge=True)
        batch.set(self._priv_ref(content_id), {
            "content_id": content_id,
            "author_uid": uid,
            "context_storage_url": context_url,
            "updated_at": now,
        }, merge=True)
        batch.commit()

        return content_id, context_url

    def set_extracting_flag(self, content_id: str, value: bool) -> None:
        """상세 추출 진행 중 여부 플래그. 진행 중에는 창작 허브에서 해당 작품 진입을 막는다."""
        updates: dict = {"is_extracting": value}
        if value:
            updates["extraction_last_progress_at"] = _now()
        self._pub_ref(content_id).update(updates)

    def request_extraction_cancel(self, uid: str, content_id: str) -> None:
        """진행 중인 상세 추출에 취소를 요청한다. 실제 중단은 다음 단계 경계에서
        확인 후 이루어지며(AI 호출 도중에는 즉시 중단 불가), 완료 전에 취소가
        감지되면 보석 환불과 is_extracting 해제는 기존 오류 처리 경로가 담당한다."""
        pub_doc = self._pub_ref(content_id).get()
        if not pub_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub_doc.to_dict() or {}
        if pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if not pub_data.get("is_extracting"):
            return
        self._pub_ref(content_id).update({
            "extraction_cancel_requested": True,
            "updated_at": _now(),
        })

    def auto_save_extraction(
        self,
        uid: str,
        title: str,
        synopsis: str,
        context: str,
        extraction_result: dict,
        content_id: str,
        context_url: Optional[str] = None,
        era: Optional[str] = None,
        genre: Optional[str] = None,
        background_description: Optional[str] = None,
        is_adult: Optional[bool] = None,
    ) -> str:
        """
        v2.5 씬 추출 완료 후 자동 저장.
        - content_id 문서 업데이트 (prepare_extraction에서 선생성된 draft)
        - contents_public / contents_private: batch로 원자적 저장
        - extraction_raw: AI 원본 캐릭터 별도 컬렉션
        - context: GCS 업로드 실패 시 RuntimeError 발생 (호출자에게 전달)
        반환: content_id
        """
        now = _now()

        pub_doc = self.db.collection("contents_public").document(content_id).get()
        if not pub_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        existing_pub_data = pub_doc.to_dict() or {}
        if existing_pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        existing_chars_by_name: dict[str, dict] = {}
        priv = self.db.collection("contents_private").document(content_id).get()
        old_char_ids = {
            c.get("character_id") for c in (priv.to_dict() or {}).get("characters", [])
            if c.get("character_id")
        }
        for char in (priv.to_dict() or {}).get("characters", []):
            name = (char.get("static") or {}).get("name")
            if name:
                existing_chars_by_name[name] = char

        if not context_url:
            context_url = self._upload_context_to_storage(
                f"contents/{uid}/{content_id}/context.txt", context
            )
        if not context_url:
            raise RuntimeError("Aborting save due to context GCS upload failure.")

        raw_events = extraction_result.get("events", [])
        events = [
            _to_extracted_event_dict(e.model_dump() if hasattr(e, "model_dump") else e)
            for e in raw_events
        ]
        raw_chars = extraction_result.get("characters", [])
        extracted_characters = [
            c.model_dump() if hasattr(c, "model_dump") else c
            for c in raw_chars
        ]

        characters = [_to_extracted_character_dict(c, existing_chars_by_name) for c in extracted_characters]

        raw_scenes = extraction_result.get("scenes", [])
        scenes_meta = _build_extracted_scenes_meta(raw_scenes)

        title_i18n = extraction_result.get("title_i18n") or {}
        synopsis_i18n = extraction_result.get("synopsis_i18n") or {}
        genre_i18n = extraction_result.get("genre_i18n") or {}
        era_i18n = extraction_result.get("era_i18n") or {}

        protagonist_gender = "unknown"
        for c in characters:
            if c.get("is_protagonist"):
                protagonist_gender = (c.get("static") or {}).get("gender", "unknown")
                break

        pub_data = {
            "content_id": content_id,
            "author_uid": uid,
            "title": title or "",
            "title_i18n": title_i18n,
            "synopsis": synopsis or "",
            "synopsis_i18n": synopsis_i18n,
            "genre_i18n": genre_i18n,
            "era_i18n": era_i18n,
            "background_description": (
                background_description if background_description is not None
                else existing_pub_data.get("background_description", "")
            ),
            "era": era if era is not None else existing_pub_data.get("era", ""),
            "status": ContentStatus.SAVED.value,
            "is_extracting": False,
            "thumbnail_url": existing_pub_data.get("thumbnail_url"),
            "protagonist_gender": protagonist_gender,
            "created_at": existing_pub_data.get("created_at", now),
            "updated_at": now,
        }
        if is_adult is not None:
            pub_data["is_adult"] = is_adult

        _normalize_extracted_event_triggers(events, scenes_meta, characters)

        initial_relations = _filter_nonzero_relations(
            extraction_result.get("initial_relations") or []
        )

        priv_data = {
            "content_id": content_id,
            "author_uid": uid,
            "context_storage_url": context_url,
            "events": events,
            "characters": characters,
            "scenes": scenes_meta,
            "initial_relations": initial_relations,
            "episodes": [],
            "updated_at": now,
        }
        if era is not None or genre is not None or background_description is not None:
            priv_data["background"] = {
                **((priv.to_dict() or {}).get("background") or {}),
                **({"era": era} if era is not None else {}),
                **({"genre": genre} if genre is not None else {}),
                **({"description": background_description} if background_description is not None else {}),
            }

        batch = self.db.batch()
        batch.set(self._pub_ref(content_id), pub_data, merge=True)
        batch.set(self._priv_ref(content_id), priv_data, merge=True)
        # AI 원본 캐릭터는 별도 컬렉션에 저장 (private과 분리)
        batch.set(
            self.db.collection("extraction_raw").document(content_id),
            {
                "content_id": content_id,
                "author_uid": uid,
                "characters": extracted_characters,
                "created_at": now,
            },
        )
        batch.commit()

        new_char_ids = {c.get("character_id") for c in characters if c.get("character_id")}
        self._expire_removed_character_media(uid, content_id, old_char_ids - new_char_ids)

        logger.info(f"Auto-saved extraction: {content_id} by {uid}")
        return content_id

    def save_draft_content(
        self,
        author_uid: str,
        req: ContentDraftRequest,
        user_data: Optional[dict] = None,
    ) -> tuple[str, list, list]:
        """미완성 콘텐츠를 contents_public/private에 draft 상태로 저장."""
        now = _now()
        content_id = req.content_id
        pub_ref = None
        pub_data = {}
        priv_data = {}

        priv_exists = False
        if content_id:
            pub_ref = self._pub_ref(content_id)
            pub = pub_ref.get()
            if not pub.exists or pub.to_dict().get("author_uid") != author_uid:
                raise AppError("CONTENT_NOT_FOUND")
            pub_data = pub.to_dict()
            if pub_data.get("is_deleted"):
                raise AppError("CONTENT_HIDDEN")
            priv_snap = self._priv_ref(content_id).get()
            priv_data = priv_snap.to_dict() or {}
            priv_exists = priv_snap.exists
        else:
            limits = _get_tier_limits(user_data or {})
            self._enforce_content_slot_limit(author_uid, limits["content_slots"])
            content_id = _new_content_id()
            pub_ref = self._pub_ref(content_id)

        context_storage_url = (
            self._upload_context_to_storage(
                f"contents/{author_uid}/{content_id}/context.txt", req.context
            )
            if req.context
            else priv_data.get("context_storage_url", "")
        )

        title = req.title or "Untitled draft"
        synopsis = req.synopsis or ""
        characters_with_ids, char_ids = self._build_draft_characters_private(
            req.characters,
            existing_characters=priv_data.get("characters", []),
        )

        pub_payload = {
            "content_id": content_id,
            "author_uid": author_uid,
            "author_nickname": (user_data or {}).get("nickname", ""),
            "title": title,
            "synopsis": synopsis,
            "background_description": (
                (req.background or {}).get("description", "") if req.background is not None
                else pub_data.get("background_description", "")
            ),
            "era": (
                (req.background or {}).get("era", "") if req.background is not None
                else pub_data.get("era", "")
            ),
            "status": ContentStatus.DRAFT.value,
            "thumbnail_url": pub_data.get("thumbnail_url"),
            "eval_score": pub_data.get("eval_score", 0),
            "avg_rating": pub_data.get("avg_rating", 0.0),
            "rating_count": pub_data.get("rating_count", 0),
            "play_count": pub_data.get("play_count", 0),
            "unique_user_count": pub_data.get("unique_user_count", 0),
            "is_published": False,
            "is_adult": req.is_adult,
            "max_players": req.max_players,
            "is_deleted": False,
            "is_featured": False,
            "featured_until": None,
            "is_trending": False,
            "trending_until": None,
            "updated_at": now,
        }

        batch = self.db.batch()
        if pub_data:
            pub_payload["created_at"] = pub_data.get("created_at", now)
            batch.update(pub_ref, pub_payload)
        else:
            pub_payload["created_at"] = now
            batch.set(pub_ref, pub_payload)

        private_payload = {
            "content_id": content_id,
            "author_uid": author_uid,
            "context_storage_url": context_storage_url,
            "characters": characters_with_ids,
            "character_ids": char_ids,
            "background": req.background,
            "initial_relations": _filter_nonzero_relations(req.initial_relations),
            "events": req.events,
            "audio_settings": _resolve_character_bgm_keys(req.audio_settings, characters_with_ids),
            "eval_detail": priv_data.get("eval_detail"),
            "revenue_rate": priv_data.get("revenue_rate", 5),
            "viral_reward_granted": priv_data.get("viral_reward_granted", False),
            "total_coin_consumed": priv_data.get("total_coin_consumed", 0),
            "total_revenue_coin": priv_data.get("total_revenue_coin", 0),
            "max_players": req.max_players,
            "game_mode": req.game_mode,
            "conflict_resolution": req.conflict_resolution,
            "turn_time_limit": req.turn_time_limit,
            "timeout_change": req.timeout_change,
            "game_rules": req.game_rules,
            "allow_late_join": req.allow_late_join,
            "party_size_limit": req.party_size_limit,
            "allow_party_change": req.allow_party_change,
            "character_selection": req.character_selection,
            "character_selection_public": req.character_selection_public,
            "individual_activity_allowed": req.individual_activity_allowed,
            "temp_solo_allowed": req.temp_solo_allowed,
            "updated_at": now,
        }

        priv_ref = self._priv_ref(content_id)
        if priv_exists:
            private_payload["created_at"] = priv_data.get("created_at", now)
            batch.update(priv_ref, private_payload)
        else:
            private_payload["created_at"] = now
            batch.set(priv_ref, private_payload)
        batch.commit()

        old_char_ids = {
            c.get("character_id") for c in priv_data.get("characters", [])
            if c.get("character_id")
        }
        self._expire_removed_character_media(author_uid, content_id, old_char_ids - set(char_ids))

        logger.info(f"Draft content saved: {content_id} by {author_uid}")
        return content_id, characters_with_ids, char_ids

    # ── 조회 ───────────────────────────────────────────
    def get_content_list(
        self,
        page: int = 1,
        size: int = 20,
        featured_only: bool = False,
        trending_only: bool = False,
        include_adult: bool = False,
        search_q: Optional[str] = None,
        category: Optional[str] = None,
        play_mode: Optional[str] = None,
        lang: str = "ko",
    ) -> dict:
        cache_key = None
        if not search_q:
            cache_key = (page, size, featured_only, trending_only, include_adult, category, play_mode, lang)
            cached = _content_list_cache.get(cache_key)
            if cached is not None:
                cached_at, cached_result = cached
                ttl = (
                    _CONTENT_LIST_CACHE_TTL_FEATURED_TRENDING
                    if (featured_only or trending_only)
                    else _CONTENT_LIST_CACHE_TTL_DEFAULT
                )
                if time.time() - cached_at < ttl:
                    return cached_result

        query = (
            self.db.collection("contents_public")
            .where(filter=FieldFilter("is_registered", "==", True))
            .where(filter=FieldFilter("is_deleted", "==", False))
        )

        if not include_adult:
            query = query.where(filter=FieldFilter("is_adult", "==", False))

        if featured_only:
            query = (
                query.where(filter=FieldFilter("is_featured", "==", True))
                .where(filter=FieldFilter("is_published", "==", True))
            )

        if trending_only:
            query = (
                query.where(filter=FieldFilter("is_trending", "==", True))
                .where(filter=FieldFilter("is_published", "==", True))
            )

        query = query.order_by("created_at", direction="DESCENDING")
        docs = query.get()

        if search_q:
            q_lower = search_q.strip().lower()
            filtered = []
            for doc in docs:
                d = doc.to_dict()
                title = (d.get("title") or "").lower()
                synopsis = (d.get("synopsis") or "").lower()
                if q_lower in title or q_lower in synopsis:
                    filtered.append(doc)
            docs = filtered

        if category == "female":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("protagonist_gender") != "male"]
        elif category == "male":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("protagonist_gender") != "female"]

        if play_mode == "single":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("max_players", 1) <= 1]
        elif play_mode == "multi":
            docs = [d for d in docs if (d.to_dict() if hasattr(d, 'to_dict') else d).get("max_players", 1) > 1]

        total = len(docs)
        start = (page - 1) * size
        paged = docs[start:start + size]

        author_uids = {doc.to_dict()["author_uid"] for doc in paged}
        author_grades: dict[str, str] = {}
        if author_uids:
            user_refs = [self.db.collection("users").document(uid) for uid in author_uids]
            for udoc in self.db.get_all(user_refs):
                if udoc.exists:
                    udata = udoc.to_dict() or {}
                    g = udata.get("creator_grade", {})
                    author_grades[udoc.id] = g.get("grade") if isinstance(g, dict) else (g or "player")

        items = []
        for doc in paged:
            d = doc.to_dict()
            a_uid = d["author_uid"]
            items.append({
                "content_id": d["content_id"],
                "author_uid": a_uid,
                "author_nickname": d.get("author_nickname", ""),
                "title": _localized_title(d, lang),
                "synopsis": _localized_synopsis(d, lang),
                "background_description": d.get("background_description", ""),
                "era": _localized_era(d, lang),
                "genre": _localized_genre(d, lang),
                "status": d.get("status", ContentStatus.PUBLISHED.value if d.get("is_published") else ContentStatus.SAVED.value),
                "thumbnail_url": d.get("thumbnail_url"),
                "eval_score": d.get("eval_score", 0),
                "avg_rating": d.get("avg_rating", 0.0),
                "rating_count": d.get("rating_count", 0),
                "is_adult": d.get("is_adult", False),
                "is_featured": d.get("is_featured", False),
                "is_trending": d.get("is_trending", False),
                "play_count": d.get("play_count", 0),
                "max_players": d.get("max_players", 1),
                "protagonist_gender": d.get("protagonist_gender", "unknown"),
                "author_is_pro_creator": author_grades.get(a_uid) == "pro_creator",
                "created_at": d.get("created_at"),
            })

        result = {"items": items, "total": total, "page": page, "size": size}
        if cache_key is not None:
            _content_list_cache[cache_key] = (time.time(), result)
        return result

    def get_content_detail(self, content_id: str, is_adult_verified: bool = False) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")

        pub_data = pub.to_dict()
        # is_deleted(삭제됨)은 항상 차단
        if pub_data.get("is_deleted"):
            raise AppError("CONTENT_HIDDEN")
        if pub_data.get("is_adult") and not is_adult_verified:
            raise AppPermissionError("ADULT_VERIFICATION_REQUIRED")

        priv = self._priv_ref(content_id).get()
        if not priv.exists:
            raise AppError("CONTENT_DATA_NOT_FOUND")

        priv_data = priv.to_dict()

        characters_out = []
        for char in priv_data.get("characters", []):
            characters_out.append({
                "character_id": char["character_id"],
                "static": char.get("static") or {},
                "behavioral": char.get("behavioral") or {},
                "dynamic": char.get("dynamic") or char.get("internal", {}),
                "relationships": char.get("relationships", {}),
                "is_protagonist": char.get("is_protagonist", False),
            })

        context = _download_context_from_storage(priv_data.get("context_storage_url", ""))

        author_data = self.db.collection("users").document(pub_data["author_uid"]).get().to_dict() or {}

        return {
            "content_id": content_id,
            "author_uid": pub_data["author_uid"],
            "author_nickname": author_data.get("nickname", ""),
            "title": pub_data["title"],
            "synopsis": pub_data["synopsis"],
            "thumbnail_url": pub_data.get("thumbnail_url"),
            "status": pub_data.get("status", ContentStatus.PUBLISHED.value if pub_data.get("is_published") else ContentStatus.SAVED.value),
            "context": context,
            "characters": characters_out,
            "background": priv_data.get("background"),
            "initial_relations": priv_data.get("initial_relations", []),
            "events": priv_data.get("events", []),
            "audio_settings": priv_data.get("audio_settings", {}),
            "is_adult": pub_data.get("is_adult", False),
            "is_appropriate": pub_data.get("is_appropriate"),
            "avg_rating": pub_data.get("avg_rating", 0.0),
            "rating_count": pub_data.get("rating_count", 0),
            "max_players": priv_data.get("max_players", 1),
            "game_mode": priv_data.get("game_mode", "sync"),
            "conflict_resolution": priv_data.get("conflict_resolution", "host"),
            "turn_time_limit": priv_data.get("turn_time_limit", 0),
            "timeout_change": priv_data.get("timeout_change", "none"),
            "game_rules": priv_data.get("game_rules", ""),
            "allow_late_join": priv_data.get("allow_late_join", False),
            "party_size_limit": priv_data.get("party_size_limit", 1),
            "allow_party_change": priv_data.get("allow_party_change", False),
            "character_selection": priv_data.get("character_selection", "player"),
            "character_selection_public": priv_data.get("character_selection_public", True),
        }

    def ensure_share_token(self, content_id: str, pub_data: dict | None = None) -> str:
        """콘텐츠의 공유 토큰(비공개 콘텐츠 조회용)을 반환. 없으면 새로 발급해 저장."""
        if pub_data is None:
            pub_data = self._pub_ref(content_id).get().to_dict() or {}
        token = pub_data.get("share_token")
        if not token:
            token = secrets.token_urlsafe(16)
            self._pub_ref(content_id).update({"share_token": token, "updated_at": _now()})
        return token

    def share_content(self, content_id: str, uid: str) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict() or {}
        if pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return {"share_token": self.ensure_share_token(content_id, pub_data)}

    def get_my_content(self, author_uid: str, content_id: str) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")
        priv_data = self._priv_ref(content_id).get().to_dict() or {}
        context = _download_context_from_storage(priv_data.get("context_storage_url", ""))
        status = pub_data.get("status", ContentStatus.PUBLISHED.value if pub_data.get("is_published") else ContentStatus.SAVED.value)
        _DYNAMIC_ACTIONS = {"goals", "plans"}
        characters = []
        for c in priv_data.get("characters") or []:
            actions = {k: v for k, v in (c.get("actions") or {}).items() if k not in _DYNAMIC_ACTIONS}
            characters.append({
                k: v for k, v in c.items()
                if k not in {"initial_state", "relationships"}
            } | {"actions": actions})
        episodes = []
        for ep in priv_data.get("episodes") or []:
            off, length = ep.get("char_offset", 0), ep.get("char_length", 0)
            episodes.append({**ep, "text": context[off:off + length]})
        is_extracting = bool(pub_data.get("is_extracting")) and not _is_extraction_stale(pub_data)
        return {**pub_data, **priv_data, "characters": characters, "episodes": episodes, "status": status, "context": context, "is_extracting": is_extracting}

    # ── 수정 ───────────────────────────────────────────
    def update_content(self, author_uid: str, content_id: str, req: ContentUpdateRequest) -> list[str]:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        now = _now()
        pub_updates = {"updated_at": now}
        priv_updates = {"updated_at": now}

        if req.title is not None:
            pub_updates["title"] = req.title
        if req.synopsis is not None:
            pub_updates["synopsis"] = req.synopsis
        if req.is_adult is not None:
            pub_updates["is_adult"] = req.is_adult
        if req.context is not None:
            url = self._upload_context_to_storage(
                f"contents/{pub_data['author_uid']}/{content_id}/context.txt", req.context
            )
            priv_updates["context_storage_url"] = url
        removed_char_ids: set[str] = set()
        char_ids: list[str] = []
        if req.characters is not None:
            priv_data = self._priv_ref(content_id).get(field_paths=["characters"]).to_dict() or {}
            old_char_ids = {
                c.get("character_id") for c in priv_data.get("characters", [])
                if c.get("character_id")
            }
            characters_with_ids, char_ids = self._build_characters_private(
                req.characters,
                existing_characters=priv_data.get("characters", []),
            )
            priv_updates["characters"] = characters_with_ids
            priv_updates["character_ids"] = char_ids
            removed_char_ids = old_char_ids - set(char_ids)
        if req.background is not None:
            priv_updates["background"] = req.background.model_dump(mode="json")
            pub_updates["background_description"] = req.background.description
            pub_updates["era"] = req.background.era
        if req.initial_relations is not None:
            roster = priv_updates.get("characters")
            if roster is None:
                existing = self._priv_ref(content_id).get(field_paths=["characters"]).to_dict() or {}
                roster = existing.get("characters", [])
            priv_updates["initial_relations"] = _filter_nonzero_relations(req.initial_relations)
        if req.events is not None:
            roster = priv_updates.get("characters")
            if roster is None:
                existing = self._priv_ref(content_id).get(field_paths=["characters"]).to_dict() or {}
                roster = existing.get("characters", [])
            events_data = [e.model_dump() for e in req.events]
            _resolve_trigger_char_ids(events_data, build_name_to_id(roster))
            priv_updates["events"] = events_data
        if req.audio_settings is not None:
            roster = priv_updates.get("characters")
            if roster is None:
                existing = self._priv_ref(content_id).get(field_paths=["characters"]).to_dict() or {}
                roster = existing.get("characters", [])
            priv_updates["audio_settings"] = _resolve_character_bgm_keys(req.audio_settings, roster)
        if req.max_players is not None:
            priv_updates["max_players"] = req.max_players
            pub_updates["max_players"] = req.max_players
        if req.game_mode is not None:
            priv_updates["game_mode"] = req.game_mode.value if hasattr(req.game_mode, 'value') else req.game_mode
        if req.conflict_resolution is not None:
            priv_updates["conflict_resolution"] = (
                req.conflict_resolution.value
                if hasattr(req.conflict_resolution, "value")
                else req.conflict_resolution
            )
        if req.turn_time_limit is not None:
            priv_updates["turn_time_limit"] = req.turn_time_limit
        if req.timeout_change is not None:
            priv_updates["timeout_change"] = req.timeout_change.value if hasattr(req.timeout_change, 'value') else req.timeout_change
        if req.game_rules is not None:
            priv_updates["game_rules"] = req.game_rules
        if req.allow_late_join is not None:
            priv_updates["allow_late_join"] = req.allow_late_join
        if req.party_size_limit is not None:
            priv_updates["party_size_limit"] = req.party_size_limit
        if req.allow_party_change is not None:
            priv_updates["allow_party_change"] = req.allow_party_change
        if req.character_selection is not None:
            priv_updates["character_selection"] = (
                req.character_selection.value
                if hasattr(req.character_selection, "value")
                else req.character_selection
            )
        if req.character_selection_public is not None:
            priv_updates["character_selection_public"] = req.character_selection_public
        if req.individual_activity_allowed is not None:
            priv_updates["individual_activity_allowed"] = req.individual_activity_allowed
        if req.temp_solo_allowed is not None:
            priv_updates["temp_solo_allowed"] = req.temp_solo_allowed

        status = pub_data.get("status")
        has_changes = len(pub_updates) > 1 or len(priv_updates) > 1
        if has_changes and status in (ContentStatus.REGISTERED.value, ContentStatus.PUBLISHED.value):
            pub_updates["status"] = ContentStatus.SAVED.value
        if pub_data.get("is_published") and has_changes:
            pub_updates["is_published"] = False
            pub_updates["unpublished_at"] = now

        if len(pub_updates) > 1:
            self._pub_ref(content_id).update(pub_updates)
        if len(priv_updates) > 1:
            self._priv_ref(content_id).update(priv_updates)
        self._expire_removed_character_media(author_uid, content_id, removed_char_ids)
        return char_ids

    # ── 편집 진입 스냅샷 ───────────────────────────────
    def save_entry_snapshot(self, author_uid: str, content_id: str) -> None:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")
        priv_data = self._priv_ref(content_id).get().to_dict() or {}

        context_url = priv_data.get("context_storage_url", "")
        snapshot_url = ""
        if context_url:
            snapshot_path = f"contents/{author_uid}/{content_id}/context_snapshot.txt"
            context_text = _download_context_from_storage(context_url)
            if context_text:
                snapshot_url = self._upload_context_to_storage(snapshot_path, context_text)

        scene_ids = set()
        try:
            scenes_col = self.db.collection("scene_chunks").document(content_id).collection("scenes")
            for doc in scenes_col.select([]).stream():
                scene_ids.add(doc.id)
        except Exception:
            pass

        snap_doc = {
            "pub_data": pub_data,
            "priv_data": priv_data,
            "context_snapshot_url": snapshot_url,
            "scene_ids": list(scene_ids),
            "created_at": _now(),
        }
        self.db.collection("contents_private").document(content_id) \
            .collection("snapshots").document("entry").set(snap_doc)

    def restore_entry_snapshot(self, author_uid: str, content_id: str) -> bool:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if (pub.to_dict() or {}).get("author_uid") != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        snap_ref = self.db.collection("contents_private").document(content_id) \
            .collection("snapshots").document("entry")
        snap = snap_ref.get()
        if not snap.exists:
            return False

        snap_data = snap.to_dict()
        batch = self.db.batch()
        batch.set(self._pub_ref(content_id), snap_data["pub_data"])

        priv_restore = snap_data["priv_data"]
        snapshot_ctx_url = snap_data.get("context_snapshot_url", "")
        if snapshot_ctx_url:
            original_path = f"contents/{author_uid}/{content_id}/context.txt"
            ctx_text = _download_context_from_storage(snapshot_ctx_url)
            if ctx_text:
                orig_url = self._upload_context_to_storage(original_path, ctx_text)
                priv_restore["context_storage_url"] = orig_url

        batch.set(self._priv_ref(content_id), priv_restore)
        batch.delete(snap_ref)
        batch.commit()

        original_scene_ids = set(snap_data.get("scene_ids", []))
        self._cleanup_added_scenes(content_id, original_scene_ids)
        return True

    def _cleanup_added_scenes(self, content_id: str, original_ids: set[str]) -> None:
        try:
            scenes_col = self.db.collection("scene_chunks").document(content_id).collection("scenes")
            del_batch = self.db.batch()
            count = 0
            removed_ids = []
            for doc in scenes_col.select([]).stream():
                if doc.id not in original_ids:
                    del_batch.delete(doc.reference)
                    removed_ids.append(doc.id)
                    count += 1
                    if count % 500 == 0:
                        del_batch.commit()
                        del_batch = self.db.batch()
            if count % 500 != 0:
                del_batch.commit()
            if removed_ids:
                try:
                    from app.core.supabase_client import get_supabase
                    sb = get_supabase()
                    if sb:
                        sb.table("scene_embeddings").delete().eq(
                            "content_id", content_id
                        ).in_("scene_id", removed_ids).execute()
                except Exception as e:
                    logger.warning(f"Snapshot restore embedding cleanup failed: {e}")
        except Exception as e:
            logger.warning(f"Snapshot restore scene cleanup failed: {e}")

    def delete_entry_snapshot(self, author_uid: str, content_id: str) -> None:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            return
        if (pub.to_dict() or {}).get("author_uid") != author_uid:
            return
        snap_ref = self.db.collection("contents_private").document(content_id) \
            .collection("snapshots").document("entry")
        snap_ref.delete()

    # ── 에피소드 삭제 ──────────────────────────────────
    def delete_episode(self, author_uid: str, content_id: str, episode_id: str) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if (pub.to_dict() or {}).get("author_uid") != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}
        episodes = priv_data.get("episodes", [])

        target = None
        remaining = []
        for ep in episodes:
            if ep.get("episode_id") == episode_id:
                target = ep
            else:
                remaining.append(ep)
        if target is None:
            raise AppError("EPISODE_NOT_FOUND")

        ep_title = target.get("title", "")
        context_url = priv_data.get("context_storage_url", "")
        full_context = _download_context_from_storage(context_url) if context_url else ""
        off, length = target.get("char_offset", 0), target.get("char_length", 0)
        ep_text = full_context[off:off + length] if full_context else ""
        if ep_text and context_url:
            block = f"### {ep_title}\n\n{ep_text}" if ep_title else ep_text
            match = block if block in full_context else (ep_text if ep_text in full_context else None)
            if match:
                new_context = full_context.replace(match, "").strip()
                new_context = "\n\n".join(p for p in new_context.split("\n\n") if p.strip())
                new_url = self._upload_context_to_storage(
                    f"contents/{author_uid}/{content_id}/context.txt", new_context
                )
                context_url = new_url

                # 삭제로 context가 줄어들었으므로 이후 에피소드들의 char_offset 재계산
                cursor = 0
                for ep in remaining:
                    t_off, t_len = ep.get("char_offset", 0), ep.get("char_length", 0)
                    t = full_context[t_off:t_off + t_len]
                    if not t:
                        continue
                    idx = new_context.find(t, cursor)
                    if idx != -1:
                        ep["char_offset"] = idx
                        cursor = idx + len(t)

        for i, ep in enumerate(remaining):
            ep["episode_number"] = i + 1

        now = _now()
        self._priv_ref(content_id).update({
            "episodes": remaining,
            "context_storage_url": context_url,
            "updated_at": now,
        })
        self._pub_ref(content_id).update({"updated_at": now})

        return {"deleted_episode_id": episode_id, "remaining_count": len(remaining)}

    # ── 복제 ───────────────────────────────────────────
    def duplicate_content(self, author_uid: str, content_id: str) -> dict:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict() or {}
        if pub_data.get("author_uid") != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        user_data = self.db.collection("users").document(author_uid).get().to_dict() or {}
        limits = _get_tier_limits(user_data)
        self._enforce_content_slot_limit(author_uid, limits["content_slots"])

        priv = self._priv_ref(content_id).get()
        priv_data = priv.to_dict() or {} if priv.exists else {}

        new_id = _new_content_id()
        now = _now()
        original_title = pub_data.get("title", "")

        # title_i18n(ko/en/ja/zh)에도 언어별 "복사본" 접미사를 반영한다.
        _duplicate_suffix = {"ko": " (복사본)", "en": " (Copy)", "ja": " (コピー)", "zh": " (副本)"}
        title_i18n = dict(pub_data.get("title_i18n") or {})
        for lang, suffix in _duplicate_suffix.items():
            if title_i18n.get(lang):
                title_i18n[lang] = f"{title_i18n[lang]}{suffix}"

        new_pub = {
            **pub_data,
            "content_id": new_id,
            "title": f"{original_title} (복사본)",
            "title_i18n": title_i18n,
            "status": "draft",
            "is_published": False,
            "is_registered": False,
            # 원본이 추출 진행 중(is_extracting)이어도 복사본은 새 초안이므로 상속하지 않는다.
            "is_extracting": False,
            "eval_score": 0,
            "avg_rating": 0.0,
            "rating_count": 0,
            "play_count": 0,
            "unique_user_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        new_pub.pop("published_at", None)
        new_pub.pop("unpublished_at", None)

        new_priv = {
            **priv_data,
            "content_id": new_id,
            "author_uid": author_uid,
            "created_at": now,
            "updated_at": now,
        }

        batch = self.db.batch()
        batch.set(self._pub_ref(new_id), new_pub)
        batch.set(self._priv_ref(new_id), new_priv)
        batch.commit()

        logger.info(f"Content duplicated: {content_id} → {new_id} by {author_uid}")
        return {"content_id": new_id, "title": new_pub["title"], "status": "draft"}

    # ── 삭제 ───────────────────────────────────────────
    def delete_content(self, author_uid: str, content_id: str) -> None:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if pub.to_dict()["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")
        now = _now()
        self._pub_ref(content_id).update({
            "is_deleted": True,
            "is_published": False,
            "status": pub.to_dict().get("status", ContentStatus.SAVED.value),
            "updated_at": now,
        })
        logger.info(f"Content deleted: {content_id} by {author_uid}")

    # ── 콘텐츠 등록 ────────────────────────────────────
    # ── 캐릭터 병합 ─────────────────────────────────────────────

    def merge_characters(
        self,
        content_id: str,
        author_uid: str,
        char_a_id: str,
        char_b_id: str,
        auto_name_priority: bool = False,
    ) -> None:
        """캐릭터 A를 캐릭터 B에 병합. A는 제거되고 B가 존재 유지.

        - A의 호칭·미보유 static/behavioral 정보를 B로 이전
        - 관계(relationships, initial_relations)에서 A → B 교체
        - 이벤트 트리거 내 A 이름 참조를 B로 교체
        """
        if char_a_id == char_b_id:
            raise AppError("CANNOT_MERGE_CHARACTER_WITH_ITSELF")

        pub = self._pub_ref(content_id).get()
        if not pub.exists or (pub.to_dict() or {}).get("author_uid") != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        priv_snap = self._priv_ref(content_id).get()
        if not priv_snap.exists:
            raise AppError("CONTENT_DATA_NOT_FOUND")
        priv_data = priv_snap.to_dict() or {}

        characters: list[dict] = [dict(c) for c in priv_data.get("characters", [])]
        events: list[dict] = [dict(e) for e in priv_data.get("events", [])]
        initial_relations: list[dict] = list(priv_data.get("initial_relations", []))

        char_a = next((c for c in characters if c.get("character_id") == char_a_id), None)
        char_b = next((c for c in characters if c.get("character_id") == char_b_id), None)
        if not char_a:
            raise AppError("CHARACTER_NOT_FOUND")
        if not char_b:
            raise AppError("CHARACTER_NOT_FOUND")

        name_a = (char_a.get("static") or {}).get("name", "")
        name_b = (char_b.get("static") or {}).get("name", "")
        merged_name = (name_a if len(name_a) > len(name_b) else name_b) if auto_name_priority else name_b

        # ── static 병합 (B에 없는 정보를 A에서 보완)
        static_a: dict = dict(char_a.get("static") or {})
        static_b: dict = dict(char_b.get("static") or {})
        static_b["name"] = merged_name

        titles_b: list[str] = list(static_b.get("titles") or [])
        names_to_add = []
        if name_a and name_a != merged_name:
            names_to_add.append(name_a)
        if name_b and name_b != merged_name:
            names_to_add.append(name_b)

        for t in (static_a.get("titles") or []) + names_to_add:
            if t and t not in titles_b and t != merged_name:
                titles_b.append(t)
        static_b["titles"] = titles_b

        if not static_b.get("base_image_url") and static_a.get("base_image_url"):
            static_b["base_image_url"] = static_a["base_image_url"]
            static_b["closeup_image_url"] = static_a.get("closeup_image_url") or ""
        if static_b.get("gender") in (None, "", "unknown") and static_a.get("gender") not in (None, "", "unknown"):
            static_b["gender"] = static_a["gender"]
        if not static_b.get("age") and static_a.get("age"):
            static_b["age"] = static_a["age"]
        if static_b.get("age_group") in (None, "", "불명") and static_a.get("age_group") not in (None, "", "불명"):
            static_b["age_group"] = static_a["age_group"]
        if not static_b.get("voice_profile") and static_a.get("voice_profile"):
            static_b["voice_profile"] = static_a["voice_profile"]
        for field in ("race", "personality", "job", "secret", "hidden", "forbidden",
                      "appearance", "face", "body_type", "skin_tone", "atmosphere",
                      "speech_style", "talent"):
            if not static_b.get(field) and static_a.get(field):
                static_b[field] = static_a[field]

        # ── behavioral 병합 (B에 없는 정보를 A에서 보완)
        beh_a: dict = dict(char_a.get("behavioral") or {})
        beh_b: dict = dict(char_b.get("behavioral") or {})
        for field in ("background", "goals", "plans", "tasks", "values",
                      "restrictions", "desires", "abilities", "trauma"):
            if not beh_b.get(field) and beh_a.get(field):
                beh_b[field] = beh_a[field]

        # ── 관계 병합 (A의 관계를 B로 이전, 중복 없이)
        rels_a: dict = dict(char_a.get("relationships") or {})
        rels_b: dict = dict(char_b.get("relationships") or {})
        for other_id, rel_val in rels_a.items():
            if other_id == char_b_id:
                continue
            if other_id not in rels_b:
                rels_b[other_id] = rel_val
        rels_b.pop(char_a_id, None)

        for char in characters:
            if char.get("character_id") in (char_a_id, char_b_id):
                continue
            rels: dict = dict(char.get("relationships") or {})
            if char_a_id in rels:
                if char_b_id not in rels:
                    rels[char_b_id] = rels.pop(char_a_id)
                else:
                    rels.pop(char_a_id)
                char["relationships"] = rels

        char_b["static"] = static_b
        char_b["behavioral"] = beh_b
        char_b["relationships"] = rels_b

        # ── 이벤트 내 이름 참조 교체
        def _rename_list(lst: list[str]) -> list[str]:
            result: list[str] = []
            for item in lst:
                target = merged_name if item in (name_a, name_b) else item
                if target not in result:
                    result.append(target)
            return result

        # required_characters/forbidden_characters는 character_id 기반이므로 id로 직접 교체
        def _rename_id_list(lst: list[str]) -> list[str]:
            result: list[str] = []
            for item in lst:
                target = char_b_id if item == char_a_id else item
                if target not in result:
                    result.append(target)
            return result

        for event in events:
            triggers: dict = dict(event.get("triggers") or {})
            triggers["required_characters"] = _rename_id_list(triggers.get("required_characters") or [])
            triggers["forbidden_characters"] = _rename_id_list(triggers.get("forbidden_characters") or [])
            for cs in (triggers.get("character_states") or []):
                if cs.get("character_name") == char_a_id:
                    cs["character_name"] = char_b_id
            for cr in (triggers.get("character_relations") or []):
                if cr.get("char_a") == char_a_id:
                    cr["char_a"] = char_b_id
                if cr.get("char_b") == char_a_id:
                    cr["char_b"] = char_b_id
            for cl in (triggers.get("character_locations") or []):
                if cl.get("character_name") in (name_a, name_b):
                    cl["character_name"] = merged_name
            if triggers:
                event["triggers"] = triggers

            focc: dict | None = event.get("first_occurrence_condition")
            if isinstance(focc, dict):
                cc: dict = dict(focc.get("character_changes") or {})
                if name_a in cc:
                    val = cc.pop(name_a)
                    if merged_name not in cc:
                        cc[merged_name] = val
                if name_b in cc and name_b != merged_name:
                    val = cc.pop(name_b)
                    if merged_name not in cc:
                        cc[merged_name] = val
                    focc = {**focc, "character_changes": cc}
                    event["first_occurrence_condition"] = focc

        # ── initial_relations (이름 기반) — A → B 교체 및 중복 제거
        updated_rels: list[dict] = []
        seen_pairs: set[tuple] = set()
        for rel in initial_relations:
            a = merged_name if rel.get("char_a") in (name_a, name_b) else rel.get("char_a")
            b = merged_name if rel.get("char_b") in (name_a, name_b) else rel.get("char_b")
            if a == b:
                continue
            pair = (a, b)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            updated_rels.append({**rel, "char_a": a, "char_b": b})

        if char_a.get("is_protagonist"):
            char_b["is_protagonist"] = True

        characters = [c for c in characters if c.get("character_id") != char_a_id]

        self._priv_ref(content_id).update({
            "characters": characters,
            "events": events,
            "initial_relations": updated_rels,
            "updated_at": _now(),
        })
        self._expire_removed_character_media(author_uid, content_id, {char_a_id})

    def find_character_merge_candidates(self, content_id: str, author_uid: str) -> list[dict]:
        """추출로 저장된 캐릭터 중 짧은 이름이 정확히 하나의 긴 이름에만 포함되는
        경우를 병합 후보로 제안한다(자동 병합하지 않음 — 사용자가 팝업에서 항목별로
        확인 후 선택 반영). 문맥 근거 없는 자동 병합은 서로 다른 인물을 잘못 합칠
        수 있어(merge_characters 대비 참고), 후보 제시 + 사용자 확인 방식으로 처리한다.
        외자(1자) 이름은 우연한 포함 관계가 흔하므로 제외한다."""
        pub = self._pub_ref(content_id).get()
        if not pub.exists or (pub.to_dict() or {}).get("author_uid") != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}
        names: dict[str, str] = {
            c["character_id"]: (c.get("static") or {}).get("name", "")
            for c in priv_data.get("characters", []) if c.get("character_id")
        }
        names = {cid: n for cid, n in names.items() if n}

        owners: dict[str, set[str]] = {}
        for shorter_id, shorter_name in names.items():
            if len(shorter_name) < 2:
                continue
            for longer_id, longer_name in names.items():
                if longer_id == shorter_id or len(longer_name) <= len(shorter_name):
                    continue
                if shorter_name in longer_name:
                    owners.setdefault(shorter_id, set()).add(longer_id)

        candidates = []
        for shorter_id, longer_ids in owners.items():
            if len(longer_ids) != 1:
                continue
            longer_id = next(iter(longer_ids))
            candidates.append({
                "short_character_id": shorter_id,
                "short_name": names[shorter_id],
                "long_character_id": longer_id,
                "long_name": names[longer_id],
            })
        return candidates

    def register_content(self, content_id: str, uid: str) -> dict:
        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        score = data.get("eval_score") or 0
        if score < EVAL_MIN_PUBLISH:
            raise AppError("EVAL_SCORE_INSUFFICIENT", score=score, min_score=EVAL_MIN_PUBLISH)
        if data.get("is_appropriate") is False:
            raise AppError("CONTENT_SUITABILITY_CHECK_FAILED")

        now = _now()
        pub_ref.update({
            "status": ContentStatus.REGISTERED.value,
            "is_registered": True,
            "is_published": False,
            "registered_at": now,
            "updated_at": now,
        })
        logger.info(f"Content registered: {content_id} by {uid}")
        return {
            "message": "작품등록(비공개) 상태로 변경되었습니다.",
            "content_id": content_id,
            "status": ContentStatus.REGISTERED.value,
            "registered_at": now.isoformat(),
        }

    # ── 콘텐츠 퍼블리시 ─────────────────────────────────────
    def publish_content(self, content_id: str, uid: str) -> dict:
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        grade_info = user_data.get("creator_grade") or {}
        grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)
        if grade not in ("creator", "pro_creator"):
            raise AppPermissionError("CREATOR_GRADE_REQUIRED")

        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if data.get("is_published"):
            return {"message": "이미 퍼블리시된 작품입니다.", "content_id": content_id}
        if data.get("copyright_hold"):
            # 저작권 침해 우려로 공개 보류 중 — 매니저 해제 전까지 퍼블리시 불가.
            raise AppError("COPYRIGHT_HOLD_ACTIVE")
        score = data.get("eval_score") or 0
        if score < 60:
            raise AppError("EVAL_SCORE_INSUFFICIENT", score=score, min_score=60)

        now = _now()
        pub_ref.update({
            "status": ContentStatus.PUBLISHED.value,
            "is_published": True,
            "published_at": now,
            "updated_at": now,
        })
        logger.info(f"Content published manually: {content_id} by {uid}")

        # 첫 콘텐츠 게시 보상 — viral 보상과 동일하게 best-effort 자동 지급.
        # (수령 여부·자격 검사는 grant 트랜잭션 내부에서 처리된다)
        if not (user_data.get("reward_flags") or {}).get("first_content_posted"):
            try:
                from app.shared.credit_engine import CreditEngine
                CreditEngine(self.db).grant_first_content_reward(uid)
            except Exception as e:
                logger.warning(f"First content reward failed: {e}")
        return {
            "message": "콘텐츠가 퍼블리시되었습니다.",
            "content_id": content_id,
            "status": ContentStatus.PUBLISHED.value,
            "published_at": now.isoformat(),
        }

    # ── 언퍼블리시 ────────────────────────────────────────
    def unpublish_content(self, content_id: str, uid: str) -> dict:
        pub_ref = self._pub_ref(content_id)
        doc = pub_ref.get()
        if not doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        data = doc.to_dict()
        if data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if not data.get("is_published"):
            return {
                "message": "이미 공개되지 않은 상태입니다.",
                "content_id": content_id,
                "status": data.get("status", ContentStatus.REGISTERED.value),
            }
        now = _now()
        pub_ref.update({
            "status": ContentStatus.REGISTERED.value,
            "is_published": False,
            "unpublished_at": now,
            "updated_at": now,
        })
        logger.info(f"Content unpublished: {content_id} by {uid}")
        return {
            "message": "작품등록(비공개) 상태로 변경되었습니다.",
            "content_id": content_id,
            "status": ContentStatus.REGISTERED.value,
        }

    # ── 흥행 기대치 평가 ──────────────────────────────────
    async def evaluate_content(self, author_uid: str, content_id: str) -> EvalResponse:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data["author_uid"] != author_uid:
            raise AppPermissionError("ACCESS_DENIED")

        priv_data = self._priv_ref(content_id).get().to_dict() or {}

        from app.models.monitor import get_user_tier
        author_data = self.db.collection("users").document(author_uid).get().to_dict() or {}
        sub_plan = (author_data.get("subscription") or {}).get("plan", "free")
        creator_grade_val = ((author_data.get("creator_grade") or {}).get("grade", "player")
                             if isinstance(author_data.get("creator_grade"), dict)
                             else str(author_data.get("creator_grade", "player")))
        tier = get_user_tier(sub_plan, creator_grade_val)
        cooldown_minutes = EVAL_COOLDOWN_MINUTES.get(tier, 60)

        eval_detail = priv_data.get("eval_detail") or {}
        next_allowed = eval_detail.get("next_eval_allowed_at")
        if cooldown_minutes > 0 and next_allowed and isinstance(next_allowed, datetime):
            if _now() < next_allowed:
                raise CooldownError(next_allowed, eval_detail)

        characters = priv_data.get("characters", [])
        max_players = pub_data.get("max_players", 1)
        if max_players <= 1:
            has_protagonist = any(c.get("is_protagonist") for c in characters)
            if not has_protagonist:
                raise AppError("PROTAGONIST_NOT_DESIGNATED")
        else:
            playable_count = sum(
                1 for c in characters
                if (c.get("static") or {}).get("is_playable", True)
            )
            if playable_count < max_players:
                raise AppError(
                    "PLAYABLE_CHARACTERS_INSUFFICIENT",
                    playable_count=playable_count, max_players=max_players,
                )

        # 참고: 한도 확인/카운터 증가(check_and_increment)는 라우트
        # (POST /content/{id}/evaluate)에서 이미 수행한다. 여기서 또 하면
        # 평가 1회당 쿼터가 2회 차감되므로 호출하지 않는다.
        from app.shared.monitor_service import MonitorService
        from app.models.monitor import RequestType
        monitor = MonitorService(self.db)

        ui_language = author_data.get("ui_language", "ko")

        from app.domains.content.services.content_eval_service import ContentEvalService, EvalFailedError
        eval_svc = ContentEvalService()
        try:
            scores, eval_cost_krw = await eval_svc.evaluate(
                characters=priv_data.get("characters", []),
                relationships=priv_data.get("initial_relations", []),
                events=priv_data.get("events", []),
                ui_language=ui_language,
            )
        except EvalFailedError:
            # 실패를 0점으로 위장하지 않는다: 기존 eval_detail/eval_score는
            # 건드리지 않고 실패 상태만 기록 → admin 재시도 배치가 재평가한다.
            self._priv_ref(content_id).update({
                "eval_status": "failed",
                "eval_failed_at": _now(),
            })
            monitor.log_request(
                author_uid, RequestType.CONTENT_EVAL,
                success=False, content_id=content_id,
            )
            raise AppError("CONTENT_EVAL_FAILED")

        monitor.log_request(
            author_uid, RequestType.CONTENT_EVAL,
            success=True,
            content_id=content_id,
            actual_cost_krw=eval_cost_krw,
        )

        now = _now()
        next_eval = now + timedelta(minutes=cooldown_minutes)
        total = scores["total"]
        is_nsfw = scores.get("is_nsfw", False)
        is_appropriate = True if pub_data.get("is_adult") else not is_nsfw

        is_featured = total >= EVAL_MIN_FEATURED
        is_creator = tier in ("creator", "pro_creator", "pro_user")
        is_published = False
        is_registered = False

        self._priv_ref(content_id).update({
            "eval_detail": {
                **scores,
                "evaluated_at": now,
                "next_eval_allowed_at": next_eval,
            },
            "eval_status": "completed",
            "eval_failed_at": None,
            "updated_at": now,
        })

        pub_updates: dict = {
            "eval_score": total,
            "is_appropriate": is_appropriate,
            "updated_at": now,
        }
        # 저작권 침해 우려 시 공개 보류(등록은 가능). 매니저가 리포트 확인 후 해제한다.
        # 오탐 위험이 있어 등록은 막지 않고, publish만 차단한다.
        if scores.get("copyright_flagged"):
            pub_updates["copyright_hold"] = True
            pub_updates["copyright_note"] = scores.get("copyright_note", "")
            pub_updates["copyright_flagged_at"] = now
        if is_published:
            pub_updates["status"] = ContentStatus.PUBLISHED.value
            pub_updates["is_published"] = True
        if is_registered:
            pub_updates["is_registered"] = True

        if is_featured:
            pub_updates["is_featured"] = True
            pub_updates["featured_until"] = now + timedelta(hours=FEATURED_HOURS)

        self._pub_ref(content_id).update(pub_updates)

        if is_featured and not priv_data.get("viral_reward_granted"):
            try:
                from app.shared.credit_engine import CreditEngine
                credit = CreditEngine(self.db)
                credit.grant_viral_content_reward(author_uid, content_id)
            except Exception as e:
                logger.warning(f"Viral reward failed: {e}")

        eval_messages = _EVAL_MESSAGES.get(ui_language, _EVAL_MESSAGES["ko"])
        if is_featured:
            msg = eval_messages["featured"]
        elif is_published:
            msg = eval_messages["published"]
        elif total >= EVAL_MIN_PUBLISH and is_appropriate:
            msg = eval_messages["eligible"]
        elif not is_appropriate:
            msg = eval_messages["inappropriate"]
        else:
            msg = eval_messages["insufficient"].format(total=total, min_score=EVAL_MIN_PUBLISH)

        logger.info(f"Content evaluated: {content_id}, score={total}")
        return EvalResponse(
            total=total,
            originality=scores["originality"],
            immersion=scores["immersion"],
            character_appeal=scores["character_appeal"],
            interactivity=scores["interactivity"],
            is_nsfw=is_nsfw,
            is_appropriate=is_appropriate,
            is_published=is_published,
            is_featured=is_featured,
            next_evaluation_at=next_eval,
            message=msg,
            reason=scores.get("reason", ""),
            copyright_flagged=scores.get("copyright_flagged", False),
            copyright_note=scores.get("copyright_note", ""),
        )

    # ── 별점 평가 ───────────────────────────────────────────────
    def rate_content(self, uid: str, content_id: str, score: int) -> dict:
        pub_doc = self._pub_ref(content_id).get()
        if not pub_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if not pub_doc.to_dict().get("ratings_enabled", False):
            raise AppError("RATING_NOT_ENABLED")

        review_ref = (
            self.db.collection("ratings")
            .document(content_id)
            .collection("reviews")
            .document(uid)
        )

        if review_ref.get().exists:
            raise AppError("ALREADY_RATED_CONTENT")

        now = _now()
        review_ref.set({"uid": uid, "score": score, "created_at": now})

        pub_ref = self._pub_ref(content_id)

        @self.db.transaction
        def update_rating(transaction):
            snap = pub_ref.get(transaction=transaction)
            data = snap.to_dict() or {}
            old_count = data.get("rating_count", 0)
            old_avg = data.get("avg_rating", 0.0)
            new_count = old_count + 1
            new_avg = round(((old_avg * old_count) + score) / new_count, 2)
            transaction.update(pub_ref, {
                "avg_rating": new_avg,
                "rating_count": new_count,
                "updated_at": now,
            })

        update_rating(self.db.transaction())
        logger.info(f"Rating added: content={content_id}, uid={uid}, score={score}")
        return {"message": "평가가 등록되었습니다.", "score": score}

    # ── 크리에이터 등급 현황 ────────────────────────────
    def get_creator_grade_status(self, uid: str) -> dict:
        user_data = self.db.collection("users").document(uid).get().to_dict() or {}
        grade_info = user_data.get("creator_grade") or {}
        grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)
        daily = user_data.get("daily_status") or {}
        attendance = daily.get("total_attendance_days", 0)
        _GRADE_FIELDS = ["eval_score", "unique_user_count", "play_count", "rating_count", "avg_rating"]
        contents = [
            c.to_dict() for c in
            self.db.collection("contents_public").where(filter=FieldFilter("author_uid", "==", uid)).select(_GRADE_FIELDS).stream()
        ]
        best_eval = max((c.get("eval_score", 0) for c in contents), default=0)
        best_unique = max((c.get("unique_user_count", 0) for c in contents), default=0)
        if grade == "player":
            return {
                "grade": grade,
                "next_grade": "creator",
                "conditions": {
                    "attendance_days": {"current": attendance, "required": CREATOR_CONDITIONS["attendance_days"], "met": attendance >= CREATOR_CONDITIONS["attendance_days"]},
                    "eval_score_80": {"current": best_eval, "required": CREATOR_CONDITIONS["eval_score"], "met": best_eval >= CREATOR_CONDITIONS["eval_score"]},
                    "unique_users_10": {"current": best_unique, "required": CREATOR_CONDITIONS["unique_users"], "met": best_unique >= CREATOR_CONDITIONS["unique_users"]},
                },
            }
        if grade == "creator":
            best_play = max((c.get("play_count", 0) for c in contents), default=0)
            best_rating_count = max((c.get("rating_count", 0) for c in contents), default=0)
            best_avg = max((c.get("avg_rating", 0.0) for c in contents), default=0.0)
            return {
                "grade": grade,
                "next_grade": "pro_creator",
                "conditions": {
                    "play_count_100": {"current": best_play, "required": PRO_CREATOR_CONDITIONS["play_count"], "met": best_play >= PRO_CREATOR_CONDITIONS["play_count"]},
                    "unique_users_30": {"current": best_unique, "required": PRO_CREATOR_CONDITIONS["unique_users"], "met": best_unique >= PRO_CREATOR_CONDITIONS["unique_users"]},
                    "rating_count_15": {"current": best_rating_count, "required": PRO_CREATOR_CONDITIONS["rating_count"], "met": best_rating_count >= PRO_CREATOR_CONDITIONS["rating_count"]},
                    "avg_rating_3_5": {"current": best_avg, "required": PRO_CREATOR_CONDITIONS["avg_rating"], "met": best_avg >= PRO_CREATOR_CONDITIONS["avg_rating"]},
                },
            }
        return {"grade": grade, "next_grade": None, "conditions": {}}

    # ── 신고 ───────────────────────────────────────────
    def report_content(self, uid: str, content_id: str, reason: str, description: str) -> dict:
        report_id = str(uuid.uuid4())
        self.db.collection("reports").document(report_id).set({
            "report_id": report_id,
            "content_id": content_id,
            "reporter_uid": uid,
            "reason": reason,
            "description": description,
            "status": "pending",
            "created_at": _now(),
        })
        logger.info(f"Report filed: {report_id}, content={content_id}, reason={reason}")
        return {"message": "신고가 접수되었습니다. 검토 후 처리됩니다.", "report_id": report_id}

    # ── 일일 통계 롤오버 + 트렌딩 자동 갱신 ─────────────
    def rotate_daily_stats(self) -> dict:
        now = _now()
        rotated = 0
        extended = 0
        ended = 0

        docs = (
            self.db.collection("contents_public")
            .where(filter=FieldFilter("is_published", "==", True))
            .where(filter=FieldFilter("is_deleted", "==", False))
            .get()
        )

        for doc in docs:
            data = doc.to_dict()
            content_id = doc.id
            updates = {}

            plays_today = data.get("plays_today", 0)
            new_users_today = data.get("new_users_today", 0)
            if plays_today > 0 or new_users_today > 0:
                updates["plays_24h"] = plays_today
                updates["new_users_24h"] = new_users_today
                updates["plays_today"] = 0
                updates["new_users_today"] = 0
                rotated += 1

            if data.get("is_trending"):
                if (
                    new_users_today >= TRENDING_MIN_NEW_USERS
                    and plays_today >= TRENDING_MIN_PLAYS
                ):
                    first_featured = data.get("featured_until")
                    trending_until = data.get("trending_until")
                    if (
                        isinstance(first_featured, datetime)
                        and isinstance(trending_until, datetime)
                        and trending_until >= first_featured + timedelta(days=TRENDING_MAX_DAYS)
                    ):
                        updates["is_trending"] = False
                        ended += 1
                    else:
                        new_until = (trending_until or now) + timedelta(hours=TRENDING_EXTEND_HOURS)
                        updates["is_trending"] = True
                        updates["trending_until"] = new_until
                        extended += 1
                else:
                    updates["is_trending"] = False
                    ended += 1
            else:
                if (
                    new_users_today >= TRENDING_MIN_NEW_USERS
                    and plays_today >= TRENDING_MIN_PLAYS
                ):
                    updates["is_trending"] = True
                    updates["trending_until"] = now + timedelta(hours=TRENDING_EXTEND_HOURS)
                    extended += 1

            featured_until = data.get("featured_until")
            if (
                data.get("is_featured")
                and isinstance(featured_until, datetime)
                and featured_until <= now
            ):
                updates["is_featured"] = False

            if updates:
                updates["updated_at"] = now
                self._pub_ref(content_id).update(updates)

        logger.info(
            f"Daily stats rotated: counted={rotated}, "
            f"trending_extended={extended}, trending_ended={ended}"
        )
        return {
            "rotated": rotated,
            "trending_extended": extended,
            "trending_ended": ended,
        }

    def extend_trending(self, content_id: str) -> bool:
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            return False
        data = pub.to_dict()
        now = _now()
        new_users_24h = data.get("new_users_24h", 0)
        plays_24h = data.get("plays_24h", 0)
        if new_users_24h >= TRENDING_MIN_NEW_USERS and plays_24h >= TRENDING_MIN_PLAYS:
            trending_until = data.get("trending_until")
            new_until = (trending_until if isinstance(trending_until, datetime) else now) \
                        + timedelta(hours=TRENDING_EXTEND_HOURS)
            self._pub_ref(content_id).update({
                "is_trending": True,
                "trending_until": new_until,
                "updated_at": now,
            })
            logger.info(f"Trending extended: {content_id} until {new_until}")
            return True
        self._pub_ref(content_id).update({
            "is_trending": False,
            "updated_at": now,
        })
        return False

    # ── 저장소 헬퍼 ──────────────────────────────────────────

    def _upload_context_to_storage(self, path: str, context: str) -> str:
        """GCS에 context 텍스트를 업로드하고 GCS URL을 반환합니다."""
        try:
            from google.cloud import storage
            from app.core.config import get_settings
            bucket_name = get_settings().gcs_bucket_name
            client = storage.Client()
            bucket = client.bucket(bucket_name)
            blob = bucket.blob(path)
            blob.upload_from_string(context, content_type="text/plain; charset=utf-8")
            return f"gs://{bucket_name}/{path}"
        except Exception as e:
            logger.warning(f"GCS context upload failed for {path}: {e}")
            return ""


# ── 크리에이터 등급 자동 승급 ──────────────────────────────────────────

def _update_content_rating_flags(uid: str, new_grade: str, db: Client, content_list: list, now: datetime) -> None:
    for c in content_list:
        cid = c.get("content_id")
        if not cid or not c.get("is_published", False):
            continue
        updates: dict = {"updated_at": now}
        if new_grade in ("creator", "pro_creator"):
            updates["ratings_enabled"] = True
        if new_grade == "pro_creator":
            updates["ratings_public"] = True
        db.collection("contents_public").document(cid).update(updates)


def check_and_upgrade_creator_grade(uid: str, db: Client) -> str | None:
    user_ref = db.collection("users").document(uid)
    user_data = user_ref.get().to_dict() or {}
    grade_info = user_data.get("creator_grade") or {}
    current_grade = grade_info.get("grade", "player") if isinstance(grade_info, dict) else str(grade_info)

    if current_grade == "pro_creator":
        return None

    _UPGRADE_FIELDS = ["eval_score", "unique_user_count", "play_count", "rating_count", "avg_rating", "content_id", "is_published"]
    contents = [
        c.to_dict() for c in
        db.collection("contents_public").where(filter=FieldFilter("author_uid", "==", uid)).select(_UPGRADE_FIELDS).stream()
    ]

    if current_grade == "player":
        daily = user_data.get("daily_status") or {}
        if daily.get("total_attendance_days", 0) < CREATOR_CONDITIONS["attendance_days"]:
            return None
        if not any(c.get("eval_score", 0) >= CREATOR_CONDITIONS["eval_score"] for c in contents):
            return None
        if not any(c.get("unique_user_count", 0) >= CREATOR_CONDITIONS["unique_users"] for c in contents):
            return None
        new_grade = "creator"
    else:
        if not any(c.get("play_count", 0) >= PRO_CREATOR_CONDITIONS["play_count"] for c in contents):
            return None
        if not any(c.get("unique_user_count", 0) >= PRO_CREATOR_CONDITIONS["unique_users"] for c in contents):
            return None
        if not any(
            c.get("rating_count", 0) >= PRO_CREATOR_CONDITIONS["rating_count"] and
            c.get("avg_rating", 0.0) >= PRO_CREATOR_CONDITIONS["avg_rating"]
            for c in contents
        ):
            return None
        new_grade = "pro_creator"

    now = _now()
    user_ref.update({"creator_grade": {"grade": new_grade, "updated_at": now}, "updated_at": now})
    _update_content_rating_flags(uid, new_grade, db, contents, now)
    logger.info(f"Creator grade upgraded: {uid} → {new_grade}")
    return new_grade


def create_content_for_publishing(
    db: Client, author_uid: str, req: ContentCreateRequest, user_data: Optional[dict] = None,
) -> str:
    """스튜디오 발행용 콘텐츠 생성 구현 (app/shared/content_publishing 포트의 구현체).

    등록은 조립 지점(entrypoints)이 담당한다 — 여기서 import 부수효과로 등록하면
    content 라우터를 마운트하지 않는 배포 단위(studio-api)에서 미등록으로 깨진다."""
    return ContentService(db).create_content(author_uid, req, user_data=user_data)


async def evaluate_content_for_studio(db: Client, author_uid: str, content_id: str) -> dict:
    """스튜디오 평가용 구현 (포트 구현체). 판정·점수 기준은 전부 여기 것을 쓴다.

    쿨다운은 예외가 아니라 답으로 돌려준다 — 스튜디오는 `CooldownError`를 import할 수
    없고(도메인 경계), 작가에게 필요한 것은 "언제 다시 되는가"이지 예외 타입이 아니다."""
    try:
        return (await ContentService(db).evaluate_content(author_uid, content_id)).model_dump(mode="json")
    except CooldownError as e:
        d = e.eval_detail or {}
        return {"cooldown": True, "next_evaluation_at": e.next_allowed_at.isoformat(),
                "total": d.get("total"), "originality": d.get("originality"),
                "immersion": d.get("immersion"), "character_appeal": d.get("character_appeal"),
                "interactivity": d.get("interactivity"), "reason": d.get("reason", ""),
                "message": str(e)}


def register_content_for_studio(db: Client, author_uid: str, content_id: str) -> dict:
    """스튜디오 등록용 구현 (포트 구현체). 60점 기준·적합성 판정은 여기 것 그대로."""
    return ContentService(db).register_content(content_id, author_uid)



def prepare_content_for_preview(uid: str, payload: dict) -> tuple[dict, dict]:
    """발행·업로드 없이, 실제 게임이 읽는 것과 같은 인물·트리거·오디오 정규화."""
    req = ContentCreateRequest.model_validate(payload)
    characters, ids = ContentService(None)._build_characters_private(req.characters)
    events = [e.model_dump(mode="json") for e in req.events]
    _resolve_trigger_char_ids(events, build_name_to_id(characters))
    public = {"author_uid": uid, "title": req.title, "synopsis": req.synopsis,
              "is_adult": req.is_adult, "ratings_enabled": False, "max_players": 1}
    private = {**req.model_dump(mode="json"), "author_uid": uid, "characters": characters,
               "character_ids": ids, "events": events, "max_players": 1,
               "initial_relations": _filter_nonzero_relations(req.initial_relations),
               "audio_settings": _resolve_character_bgm_keys(req.audio_settings, characters)}
    return public, private

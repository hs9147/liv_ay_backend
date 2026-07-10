"""
Story Manager — 마에스트로 지휘자
- 등장인물 현재 상태 (목적·가치관·감정[희노애락 0-100]·관계[호의/악의/신뢰/두려움 0-100]·비밀) 관리
- 세계 상태 (구조화 시간·사건 진행 단계 0-6·활성/완료/가능 사건 목록) 관리
- 연속 선택 보정 (보수적: 리스크 증가, 진보적: 변화 감소)
- 게임 종료 시 원작 일치율 계산
"""
import logging

logger = logging.getLogger(__name__)

# 호칭으로 저장 금지할 인칭대명사 (게임 언어별 표시 대명사 + 1·2인칭) — 4개 국어
_PRONOUNS = frozenset({
    # 한국어
    "그", "그녀", "그들", "나", "내", "저", "제", "우리", "너", "네", "당신", "그대",
    # 영어 (주격·목적격, 비교는 lower())
    "he", "she", "they", "it", "i", "me", "you", "we", "us", "them", "him", "her",
    # 일본어
    "彼", "彼女", "私", "僕", "俺", "君", "あなた",
    # 중국어
    "他", "她", "它", "我", "你", "您", "我们", "你们", "他们", "她们",
})


def _merge_time(current: dict, new: dict) -> dict:
    """시간 계층 병합. 상위 필드 변경 시 하위 필드 초기화.
    year 변경 → date/day_of_week/time_period 초기화
    date 변경 → day_of_week/time_period 초기화
    """
    result = dict(current)
    new_year = new.get("year") or ""
    new_date = new.get("date") or ""
    if new_year and new_year != result.get("year", ""):
        result["year"] = new_year
        result["date"] = new_date
        result["day_of_week"] = new.get("day_of_week") or ""
        result["time_period"] = new.get("time_period") or ""
    elif new_date and new_date != result.get("date", ""):
        result["date"] = new_date
        result["day_of_week"] = new.get("day_of_week") or ""
        result["time_period"] = new.get("time_period") or ""
    else:
        for k in ("year", "date", "day_of_week", "time_period"):
            if new.get(k):
                result[k] = new[k]
    return result


def _merge_site(current: dict, new: dict) -> dict:
    """장소 계층 병합. region 변경 시 place 초기화."""
    result = dict(current)
    new_region = new.get("region") or ""
    new_place = new.get("place") or ""
    if new_region and new_region != result.get("region", ""):
        result["region"] = new_region
        result["place"] = new_place
    else:
        if new_region:
            result["region"] = new_region
        if new_place:
            result["place"] = new_place
    return result

RISK_MODIFIER_CAP = 3.0
RISK_MODIFIER_FACTOR = 1.5
CHANGE_MODIFIER_FLOOR = 0.34
CHANGE_MODIFIER_FACTOR = 0.85

EMOTION_KEYS = ("희", "노", "애", "락")
ENERGY_KEYS = ("체력", "이성", "의지")        # 에너지: 0:고갈 ~ 100:충만 (high=좋음)
IMPAIRMENT_KEYS = ("부상", "스트레스", "피로")  # 장애: 0:없음 ~ 100:심각 (high=나쁨)

STAGE_NAMES = ["미발생", "도입", "전개", "위기", "절정", "결론", "종료"]

_STAT_DEFAULTS = {
    "emotion": {k: 50 for k in EMOTION_KEYS},
    "energy": {k: 100 for k in ENERGY_KEYS},
    "impairment": {k: 0 for k in IMPAIRMENT_KEYS},
}
_STAT_KEYS = {
    "emotion": EMOTION_KEYS,
    "energy": ENERGY_KEYS,
    "impairment": IMPAIRMENT_KEYS,
}


def _apply_stat_delta(changes: dict, state: dict, delta_key: str, stat_group: str, multiplier: float) -> None:
    delta = changes.get(delta_key, {})
    if not delta:
        return
    defaults = _STAT_DEFAULTS[stat_group]
    current = state.get(stat_group, dict(defaults))
    for key in _STAT_KEYS[stat_group]:
        if key in delta:
            current[key] = max(0, min(100, current.get(key, defaults.get(key, 50)) + round(delta[key] * multiplier)))
    state[stat_group] = current

# 조건 stat 영문 별칭 → char_states 한글 키 (emotion/energy/impairment 전체)
_STAT_EN_KO = {
    "joy": "희", "anger": "노", "sadness": "애", "pleasure": "락",
    "stamina": "체력", "reason": "이성", "will": "의지",
    "injury": "부상", "stress": "스트레스", "fatigue": "피로",
}


def _get_stat_value(char_state: dict, stat: str) -> int | None:
    """char_state에서 stat 값을 조회. 추적되지 않는 stat은 None 반환."""
    key = _STAT_EN_KO.get(stat, stat)
    for group in ("emotion", "energy", "impairment"):
        g = char_state.get(group, {})
        if key in g:
            return g.get(key)
    return None


def _check_trigger_conditions(
    triggers: dict,
    events_state: dict,
    char_states: dict,
    active_char_ids: set | None = None,
) -> bool:
    """AND 조건으로 모든 서버 사이드 트리거 조건을 검사.

    char_states는 character_id 키. triggers의 character_name/char_a/char_b/
    required_characters/forbidden_characters는 모두 character_id로 저장되어 있다.
    active_char_ids는 characters_on_scene 기반 character_id 집합.
    character_name/char_a/char_b가 비어있으면 '누군가(anyone)' 조건으로 간주하여
    무대 위 등장자(active_char_ids) 중 조건을 만족하는 대상이 하나라도 있으면 통과시킨다.
    """
    _active_ids = active_char_ids if active_char_ids is not None else set()

    for cond in triggers.get("event_stages", []):
        actual_stage = events_state.get(cond.get("event_id", ""), {}).get("stage", 0)
        min_s = cond.get("min_stage", 0)
        max_s = cond.get("max_stage", 6)
        if not (min_s <= actual_stage <= max_s):
            return False

    for cond in triggers.get("character_states", []):
        cid_cond = cond.get("character_name", "")
        stat = cond.get("stat", "")
        min_v = cond.get("min_value")
        max_v = cond.get("max_value")

        def _state_ok(cid: str) -> bool | None:
            actual = _get_stat_value(char_states.get(cid, {}), stat)
            if actual is None:
                return None  # 추적되지 않는 stat
            if min_v is not None and actual < min_v:
                return False
            if max_v is not None and actual > max_v:
                return False
            return True

        if cid_cond:
            if _state_ok(cid_cond) is False:
                return False
        elif not any(_state_ok(cid) for cid in _active_ids):
            return False  # anyone: 무대 위 등장자 중 조건을 만족하는 대상이 없음

    _REL_EN_KO = {"affection": "호의", "hostility": "악의", "trust": "신뢰", "fear": "두려움"}
    for cond in triggers.get("character_relations", []):
        id_a = cond.get("char_a") or ""
        id_b = cond.get("char_b") or ""
        relation = cond.get("relation")
        if relation is None:
            continue  # 필수 필드 누락 시 해당 조건은 건너뜀

        relation = _REL_EN_KO.get(relation, relation)
        min_v = cond.get("min_value")
        max_v = cond.get("max_value")

        def _rel_ok(a: str, b: str) -> bool:
            rel = char_states.get(a, {}).get("relationships", {}).get(b, {})
            actual = rel.get(relation, 0) if isinstance(rel, dict) else 0
            if min_v is not None and actual < min_v:
                return False
            if max_v is not None and actual > max_v:
                return False
            return True

        if id_a and id_b:
            if not _rel_ok(id_a, id_b):
                return False
        else:
            ids_a = [id_a] if id_a else list(_active_ids)
            ids_b = [id_b] if id_b else list(_active_ids)
            if not any(_rel_ok(a, b) for a in ids_a for b in ids_b if a != b):
                return False

    req_chars = triggers.get("required_characters", [])
    if req_chars and not any(c in _active_ids for c in req_chars):
        return False

    for char_id in triggers.get("forbidden_characters", []):
        if char_id in _active_ids:
            return False

    return True



def build_name_to_id(characters: list[dict]) -> dict[str, str]:
    """캐릭터 이름 → character_id. 콘텐츠 데이터(트리거·관계·initial_relations)는
    이름 기반이므로, char_states(character_id 키) 조회 시 이 매핑으로 변환한다.
    이름 충돌 시 매핑하지 않음(빈 문자열로 무효화 후 제거)."""
    mapping: dict[str, str] = {}
    for char in characters:
        name = (char.get("static") or {}).get("name", "")
        cid = char.get("character_id", "")
        if name and cid:
            mapping[name] = "" if name in mapping else cid
    return {name: cid for name, cid in mapping.items() if cid}


def build_id_to_name(characters: list[dict]) -> dict[str, str]:
    """character_id → 캐릭터 이름. char_states(character_id 키)를 사람이 읽을 수
    있는 이름으로 표시할 때(메모리 요약 등) 사용한다. 이름이 없으면 id를 그대로 사용."""
    return {
        c.get("character_id"): (c.get("static") or {}).get("name", c.get("character_id", ""))
        for c in characters
    }


def _trigger_condition_count(triggers: dict) -> int:
    return sum(
        len(triggers.get(k, []))
        for k in ("event_stages", "character_states", "character_relations",
                  "required_characters", "forbidden_characters")
    )


# 게임 종료 시 원작 일치율 축하 메시지 (ui_language별)
_MATCH_RATE_MESSAGES: dict[str, dict[str, str]] = {
    "ko": {
        "excellent": "원작을 거의 완벽하게 재현했습니다! 놀라운 이야기 감각이에요.",
        "great": "원작과 꽤 비슷하게 흘러갔네요! 이야기 감각이 뛰어나요.",
        "half": "원작과 절반 정도 일치했어요. 당신만의 이야기가 만들어졌군요.",
        "different": "원작과 많이 달라졌어요. 완전히 새로운 이야기를 만들었네요!",
    },
    "en": {
        "excellent": "You recreated the original almost perfectly! Your storytelling instincts are amazing.",
        "great": "Your story followed the original quite closely! You have a great sense of storytelling.",
        "half": "Your story matched the original about halfway. You've created a story of your own.",
        "different": "Your story diverged a lot from the original. You created a completely new story!",
    },
    "ja": {
        "excellent": "原作をほぼ完璧に再現しました！素晴らしい物語のセンスです。",
        "great": "原作とかなり近い展開でしたね！物語のセンスが優れています。",
        "half": "原作と半分ほど一致しました。あなただけの物語が生まれましたね。",
        "different": "原作から大きく変わりました。まったく新しい物語を作り上げましたね！",
    },
    "zh": {
        "excellent": "几乎完美重现了原作！你的故事感真是惊人。",
        "great": "剧情走向与原作相当接近！你的叙事感很出色。",
        "half": "与原作大约一致了一半，你创造出了属于自己的故事。",
        "different": "与原作大不相同，你创造了一个全新的故事！",
    },
}


class StoryManager:

    # ── 초기화 ──────────────────────────────────

    def init_char_states(
        self,
        characters: list[dict],
        initial_relations: list[dict] | None = None,
    ) -> dict:
        char_ids = [c.get("character_id", "") for c in characters]
        gender_by_id = {
            c.get("character_id", ""): (c.get("static") or {}).get("gender", "")
            for c in characters
        }

        def _default_title(other_id: str) -> str:
            return "그녀" if gender_by_id.get(other_id) == "female" else "그"

        char_states: dict = {}
        for char in characters:
            cid = char.get("character_id", "")
            if not cid:
                continue
            static = char.get("static") or {}
            is_protagonist = char.get("is_protagonist", False)
            init = char.get("initial_state") or {}
            char_states[cid] = {
                "is_protagonist": is_protagonist,
                "goals": "",
                "plans": "",
                "location": {
                    "region": init.get("region") or "",
                    "place": init.get("place") or "",
                },
                "emotion": {k: 50 for k in EMOTION_KEYS},
                "energy": {"체력": 100, "이성": 100, "의지": 100},
                "impairment": {"부상": 0, "스트레스": 0, "피로": 0},
                "relationships": {
                    other_id: {"호의": 0, "악의": 0, "신뢰": 0, "두려움": 0, "호칭": ""}
                    for other_id in char_ids if other_id != cid
                },
                "revealed_secrets": [],
            }

        if initial_relations:
            # initial_relations.char_a/b는 이름 → ID로 변환 후 적용
            name_to_id = build_name_to_id(characters)
            for rel in initial_relations:
                id_a = name_to_id.get(rel.get("char_a", ""), "")
                id_b = name_to_id.get(rel.get("char_b", ""), "")
                if id_a in char_states and id_b in char_states[id_a]["relationships"]:
                    char_states[id_a]["relationships"][id_b] = {
                        "호의": rel.get("affection", 0),
                        "악의": rel.get("hostility", 0),
                        "신뢰": rel.get("trust", 0),
                        "두려움": rel.get("fear", 0),
                        "호칭": "",
                    }

        return char_states

    @staticmethod
    def find_intro_events(events: list[dict], character_ids: list[str]) -> list[dict]:
        """character_ids 중 하나라도 required_characters에 포함되거나(OR 조건),
        required_characters가 없는 이벤트를 리스트 순서대로 모두 반환한다.

        등장인물 판정은 이벤트의 triggers.required_characters(character_id)를 OR로 비교한다
        (compute_possible_events의 required_characters 로직과 동일). 매칭 실패 시 events[0] 폴백.
        """
        if not events:
            return []
        ids = {c for c in character_ids if c}
        matched = []
        for ev in events:
            req = set((ev.get("triggers") or {}).get("required_characters") or [])
            if not req or (ids and ids & req):
                matched.append(ev)
        return matched or [events[0]]

    @staticmethod
    def find_intro_event(events: list[dict], character_ids: list[str]) -> dict | None:
        """find_intro_events()의 가장 빠른(앞에 있는) 결과를 반환한다."""
        matched = StoryManager.find_intro_events(events, character_ids)
        return matched[0] if matched else None

    def init_world_state(self, events: list[dict], initial_world: dict | None = None) -> dict:
        """사건 목록을 기반으로 월드 상태 초기화 (모든 사건 stage 0, 활성 없음).

        initial_world: 도입 사건의 world_state (era/period/date/time_of_day/region/place)를 초기값으로 사용.
        활성화할 사건은 activate_intro_event()로 별도 결정한다.
        """
        events_state = {
            e["event_id"]: {
                "stage": 0.0,
                "stage_summary": "",
                "similarity": 0.0,
            }
            for e in events
        }
        iw = initial_world or {}
        return {
            "current_time": {
                "year": "",
                "date": iw.get("date", ""),
                "day_of_week": "",
                "time_period": iw.get("time_of_day", ""),
            },
            "current_site": {
                "region": iw.get("region", ""),
                "place": iw.get("place", ""),
            },
            "events": events_state,
            "active_event_ids": [],
            "finished_event_ids": [],
            "possible_event_ids": [],
        }

    @staticmethod
    def _seed_initial_states(char_states: dict, triggers: dict) -> None:
        """도입 사건의 상태/관계 조건을 char_states 초기값으로 시드한다.
        조건의 min/max 평균을 사용. emotion/energy/impairment stat과 관계를 매핑한다.
        character_name/char_a/char_b는 character_id로 저장되어 있다."""
        if not triggers:
            return

        def _avg(cond: dict) -> int | None:
            vals = [v for v in (cond.get("min_value"), cond.get("max_value")) if isinstance(v, (int, float))]
            if not vals:
                return None
            return int(round(max(0, min(100, sum(vals) / len(vals)))))

        # 초기값 시드는 대상 char id가 특정돼야 적용 가능 — char id 누락 조건(anyone)은 제외.
        # (possible_event 트리거 평가에서는 char id 누락을 anyone으로 처리하는 것과 대비된다.)
        for cond in triggers.get("character_states", []):
            cid = (cond.get("character_name") or "").strip()
            if not cid or cid not in char_states:
                continue
            key = _STAT_EN_KO.get(cond.get("stat", ""), cond.get("stat", ""))
            val = _avg(cond)
            if val is None:
                continue
            for group, keys in _STAT_KEYS.items():
                if key in keys:
                    char_states[cid].setdefault(group, {})[key] = val
                    break

        rel_map = {"affection": "호의", "hostility": "악의", "trust": "신뢰", "fear": "두려움"}
        for cond in triggers.get("character_relations", []):
            id_a = (cond.get("char_a") or "").strip()
            id_b = (cond.get("char_b") or "").strip()
            if not id_a or not id_b:
                continue
            key = rel_map.get(cond.get("relation", ""))
            val = _avg(cond)
            rels = char_states.get(id_a, {}).get("relationships", {})
            if key and val is not None and id_b in rels:
                rels[id_b][key] = val

    def activate_intro_event(
        self, events: list[dict], world_state: dict, char_states: dict,
        intro_event_id: str | None = None,
        active_char_ids: list[str] | None = None,
    ) -> str | None:
        """첫 등장 이벤트를 무조건 활성화하고, possible_event_ids를 트리거 조건 기반으로 계산한다.

        intro_event_id: 활성화할 도입 사건 ID (find_intro_event 결과). 미지정 시 events[0] 사용.
        active_char_ids: possible_event_ids 계산 시 required/forbidden_characters 판정에 사용
            (게임 시작 시점엔 플레이어 캐릭터만 등장. 싱글은 protagonist 1명, 멀티는 참여 캐릭터 전원).
        도입 사건의 트리거는 게임 시작 시 클리어 (자동 활성화이므로 트리거 불필요).
        반환: 활성화된 event_id (없으면 None).
        """
        intro_id = intro_event_id or (events[0]["event_id"] if events else None)
        # 도입 사건의 상태/관계 조건을 초기값으로 시드한 뒤 트리거 클리어 (자동 활성화이므로 트리거 불필요)
        if intro_id:
            for ev in events:
                if ev.get("event_id") == intro_id:
                    self._seed_initial_states(char_states, ev.get("triggers") or {})
                    ev["triggers"] = {}
                    break
        events_state = world_state.get("events", {})
        if intro_id and intro_id in events_state:
            events_state[intro_id]["stage"] = 1.0
            world_state["active_event_ids"] = [intro_id]
        active_char_ids = [c for c in (active_char_ids or []) if c]
        possible = self.compute_possible_events(
            events, world_state, char_states, active_char_ids=set(active_char_ids),
        )
        # required_characters가 없거나 플레이어 캐릭터와 매칭되는 이벤트는 다른 트리거 조건과
        # 무관하게 possible로 노출 (anchor는 이미 active이므로 제외).
        if active_char_ids:
            for ev in self.find_intro_events(events, active_char_ids):
                eid = ev.get("event_id")
                if eid and eid != intro_id and eid not in possible:
                    possible.append(eid)
        if intro_id and intro_id not in possible:
            possible.insert(0, intro_id)
        world_state["possible_event_ids"] = possible
        return intro_id

    def compute_possible_events(
        self,
        events: list[dict],
        world_state: dict,
        char_states: dict,
        active_char_ids: set[str] | None = None,
    ) -> list[str]:
        """
        서버 사이드 AND 조건으로 가능한 사건 목록을 계산.
        체크 대상: event_stages, character_states, character_relations,
                  required_characters, forbidden_characters
        미사용: event_results, character_locations, current_time (서버 사이드 미지원)
        정렬: priority 오름차순 → 조건 수 많은 순 (안정 정렬)

        active_char_ids: 현재 장면(characters_on_scene) 기준 character_id 집합
            (character_states/character_relations의 anyone 조건, required_characters/
            forbidden_characters 판정에 사용).
        """
        events_state = world_state.get("events", {})

        event_map = {e.get("event_id", ""): e for e in events}
        active_char_ids = active_char_ids or set()

        possible = []
        for event in events:
            eid = event.get("event_id", "")
            if not eid:
                continue

            ev_state = events_state.get(eid, {})
            current_stage = ev_state.get("stage", 0.0)

            # 6.0 이상으로 종료된 사건
            if current_stage >= 6.0:
                continue

            triggers = event.get("triggers", {})

            # 트리거 조건 검사 직전/직후 확인
            is_triggered = _check_trigger_conditions(
                triggers, events_state, char_states, active_char_ids=active_char_ids,
            )

            if not is_triggered:
                continue

            possible.append(eid)

        possible.sort(key=lambda eid: (
            (event_map.get(eid) or {}).get("priority", 1),
            -_trigger_condition_count((event_map.get(eid) or {}).get("triggers", {})),
        ))
        return possible

    # ── 연속 선택 보정 ────────────────────────────

    def update_consecutive(self, layer2: dict, uid: str, choice_type: str | None) -> dict:
        party = layer2.setdefault("party_states", {}).setdefault(uid, {})
        consecutive = party.get("consecutive", {
            "last_type": None, "count": 0,
            "risk_modifier": 1.0, "change_modifier": 1.0,
        })

        if not choice_type or choice_type == "custom":
            consecutive.update({
                "last_type": choice_type, "count": 0,
                "risk_modifier": 1.0, "change_modifier": 1.0,
            })
        elif choice_type == consecutive.get("last_type"):
            consecutive["count"] = consecutive.get("count", 0) + 1
            if choice_type == "conservative":
                consecutive["risk_modifier"] = min(
                    consecutive.get("risk_modifier", 1.0) * RISK_MODIFIER_FACTOR,
                    RISK_MODIFIER_CAP,
                )
            elif choice_type == "progressive":
                consecutive["change_modifier"] = max(
                    consecutive.get("change_modifier", 1.0) * CHANGE_MODIFIER_FACTOR,
                    CHANGE_MODIFIER_FLOOR,
                )
        else:
            consecutive.update({
                "last_type": choice_type, "count": 1,
                "risk_modifier": 1.0, "change_modifier": 1.0,
            })

        party["consecutive"] = consecutive
        return consecutive

    # ── 상태 변화 적용 ────────────────────────────


    def _update_character_states(self, state_changes: dict, char_states: dict, multiplier: float, player_char_ids: set[str]) -> None:
        for changes in state_changes.get("char_states", []):
            cid = changes.get("character_id")
            if not cid:
                continue
            if cid not in char_states:
                char_states[cid] = {
                    "is_protagonist": False,
                    "values": "",
                    "emotion": {k: 50 for k in EMOTION_KEYS},
                    "energy": {"체력": 100, "이성": 100, "의지": 100},
                    "impairment": {"부상": 0, "스트레스": 0, "피로": 0},
                    "relationships": {},
                    "revealed_secrets": [],
                }
            state = char_states[cid]

            _apply_stat_delta(changes, state, "emotion_delta", "emotion", multiplier)
            _apply_stat_delta(changes, state, "energy_delta", "energy", multiplier)
            _apply_stat_delta(changes, state, "impairment_delta", "impairment", multiplier)

            location = changes.get("location", {})
            if location:
                cur_loc = state.get("location", {"region": "", "place": ""})
                if location.get("region") is not None:
                    cur_loc["region"] = location["region"]
                if location.get("place") is not None:
                    cur_loc["place"] = location["place"]
                state["location"] = cur_loc

            rel_delta = changes.get("relationship_delta", [])
            if rel_delta:
                rels = state.get("relationships", {})
                for delta in rel_delta:
                    other_id = delta.get("character_id")
                    if not other_id:
                        continue
                    current = rels.get(other_id, {"호의": 0, "악의": 0, "신뢰": 0, "두려움": 0, "호칭": ""})
                    for key in ("호의", "악의", "신뢰", "두려움"):
                        if key in delta:
                            current[key] = max(0, min(100, current.get(key, 0) + round(delta[key] * multiplier)))
                    # 플레이어→누구(부르는 호칭) 또는 누구→플레이어(불리는 호칭) 모두 허용
                    # NPC-NPC 쌍만 차단
                    if delta.get("호칭") and delta["호칭"].strip() != "미설정" and delta["호칭"].strip().lower() not in _PRONOUNS and (
                        not player_char_ids
                        or cid in player_char_ids
                        or other_id in player_char_ids
                    ):
                        current["호칭"] = delta["호칭"]
                    rels[other_id] = current
                state["relationships"] = rels

            if changes.get("reveal_secret"):
                secret = changes["reveal_secret"]
                if secret not in state["revealed_secrets"]:
                    state["revealed_secrets"].append(secret)

    def _update_event_stages(
        self,
        world_state: dict,
        events: list[dict] | None,
        estimated_risk: int,
    ) -> list[tuple[str, int, int]]:
        events_state = world_state.get("events", {})
        active_event_ids = world_state.get("active_event_ids", [])
        finished_event_ids = world_state.get("finished_event_ids", [])
        possible_event_ids = world_state.get("possible_event_ids", [])

        stage_advances: list[tuple[str, int, int]] = []
        event_map = {e.get("event_id", ""): e for e in (events or [])}

        stage_inc = estimated_risk / 100.0

        primary_id = min(
            enumerate(active_event_ids),
            key=lambda idx_eid: (
                (event_map.get(idx_eid[1]) or {}).get("priority", 1),
                -_trigger_condition_count((event_map.get(idx_eid[1]) or {}).get("triggers", {})),
                idx_eid[0],
            ),
            default=(0, None),
        )[1]

        if primary_id is not None:
            ev = events_state.get(primary_id)
            if ev is not None:
                primary_event = event_map.get(primary_id) or {}
                finished_threshold = primary_event.get("max_stage", 5) + 1
                current = ev.get("stage", 1.0)

                new = round(min(float(finished_threshold), current + stage_inc), 4)
                prev_int, new_int = int(current), int(new)

                ev["stage"] = new

                if new_int > prev_int:
                    for crossed in range(prev_int + 1, new_int + 1):
                        stage_advances.append((primary_id, crossed - 1, crossed))

                    if new_int >= finished_threshold:
                        active_event_ids.remove(primary_id)
                        if primary_event.get("allow_repeat", False):
                            ev["stage"] = 0.0
                            if primary_id not in possible_event_ids:
                                possible_event_ids.append(primary_id)
                        else:
                            if primary_id not in finished_event_ids:
                                finished_event_ids.append(primary_id)
            else:
                logger.error("  missing_state: active primary_id='%s' is not in events_state", primary_id)

        # Update lists back to world_state in case they are re-assigned or removed (though they are mutated in place)
        # It's cleaner to ensure they are set.
        world_state["active_event_ids"] = active_event_ids
        world_state["finished_event_ids"] = finished_event_ids
        world_state["possible_event_ids"] = possible_event_ids
        world_state["events"] = events_state

        return stage_advances

    def _update_time_and_place(self, time_target: dict, state_changes: dict) -> None:
        ct = state_changes.get("current_time")
        if ct:
            if isinstance(ct, dict):
                cur = time_target.get("current_time", {})
                time_target["current_time"] = _merge_time(
                    cur if isinstance(cur, dict) else {}, ct
                )
            elif isinstance(ct, str):
                time_target["current_time"] = {"year": "", "date": "", "day_of_week": "", "time_period": ct}

        cs = state_changes.get("current_site")
        if isinstance(cs, dict):
            time_target["current_site"] = _merge_site(
                time_target.get("current_site") or {}, cs
            )
    def apply_state_changes(
        self,
        layer2: dict,
        state_changes: dict,
        events: list[dict] | None = None,
        characters: list[dict] | None = None,
        estimated_change: int = 10,
        estimated_risk: int = 10,
        actor_id: str | None = None,
        characters_on_scene: list[dict] | None = None,
        player_character_ids: list[str] | None = None,
    ) -> list[tuple[str, int, int]]:
        """
        AI가 반환한 state_changes를 Layer2State에 반영.
        반환: [(event_id, prev_stage, new_stage)] — 단계가 오른 사건 목록 (stage summary 생성용)

        state_changes 형식:
        {
          "char_states": {
            "character_id": {
              "emotion_delta": {...},
              "relationship_delta": {"target_character_id": {...}},
              ...
            }
          },
          "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
          "current_place": "..."
        }
        가능한 사건 목록(possible_event_ids)은 서버 사이드에서 자동 계산됨.
        stage_delta가 있는 경우 events 파라미터로 재계산됨.

        characters: AI 응답의 character_id 키를 char_states 이름 키로 변환하는 데 사용.
        characters_on_scene: 이번 장면의 등장인물 목록(scene_data["characters_on_scene"]).
        required/forbidden_characters 판정에 사용.
        """
        if state_changes is None:
            state_changes = {}

        scene_active_char_ids: set[str] = {
            c.get("character_id", "") for c in (characters_on_scene or []) if c.get("character_id")
        }
        protagonist_ids: set[str] = {
            c.get("character_id", "") for c in (characters or []) if c.get("is_protagonist")
        }
        player_char_ids: set[str] = protagonist_ids if protagonist_ids else set(player_character_ids or [])

        char_states = layer2.get("char_states", {})
        world_state = layer2.get("world_state", {
            "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
            "current_site": {"region": "", "place": ""},
            "events": {},
            "active_event_ids": [],
            "finished_event_ids": [],
            "possible_event_ids": [],
        })

        # ── 선택 강도 보정 ──────────────────────────────────────
        _party_consecutive = (
            layer2.get("party_states", {}).get(actor_id, {}).get("consecutive", {})
            if actor_id else {}
        )
        change_modifier = _party_consecutive.get("change_modifier", 1.0)
        multiplier = (estimated_change / 100.0) * change_modifier

        # ── 캐릭터 상태 ─────────────────────────────────────────
        self._update_character_states(state_changes, char_states, multiplier, player_char_ids)

        # ── 사건 단계 ───────────────────────────────────────────
        _actor_state = layer2.get("party_states", {}).get(actor_id) if actor_id else None
        if _actor_state is not None and "current_time" not in _actor_state:
            _actor_state = None

        # stage_advances
        stage_advances = self._update_event_stages(world_state, events, estimated_risk)

        # ── 시간/장소 ────────────────────────────────────────────
        _time_target = world_state
        if _actor_state is not None:
            _time_target = _actor_state

        self._update_time_and_place(_time_target, state_changes)

        # ── possible_event_ids 재계산 ────────────────────────────
        active_event_ids = world_state.get("active_event_ids", [])
        possible_event_ids = world_state.get("possible_event_ids", [])

        if events is not None and (stage_advances or not active_event_ids):
            possible_event_ids = self.compute_possible_events(
                events, world_state, char_states, active_char_ids=scene_active_char_ids,
            )

        if _actor_state is not None:
            _actor_state["active_event_ids"] = active_event_ids
            _actor_state["possible_event_ids"] = possible_event_ids
        else:
            world_state["active_event_ids"] = active_event_ids
            world_state["possible_event_ids"] = possible_event_ids

        layer2["char_states"] = char_states
        layer2["world_state"] = world_state

        return stage_advances

    # ── 원작 일치율 계산 ───────────────────────────

    def calculate_match_rate(
        self, layer2: dict, content_private: dict, ui_language: str = "ko"
    ) -> dict:
        """
        게임 종료 시 원작과의 일치율 계산.
        = 사건별 AI 평가 similarity 합산 / 전체 사건 수
        """
        all_events = content_private.get("events", [])
        events_state = layer2.get("world_state", {}).get("events", {})

        if all_events:
            similarity_sum = sum(
                events_state.get(e["event_id"], {}).get("similarity", 0.0)
                for e in all_events
            )
            match_rate = round(similarity_sum / len(all_events), 1)
        else:
            match_rate = 0.0

        return {
            "match_rate": match_rate,
            "message": self._match_rate_message(match_rate, ui_language),
        }

    def _match_rate_message(self, rate: float, ui_language: str = "ko") -> str:
        messages = _MATCH_RATE_MESSAGES.get(ui_language, _MATCH_RATE_MESSAGES["ko"])
        if rate >= 90:
            return messages["excellent"]
        elif rate >= 70:
            return messages["great"]
        elif rate >= 50:
            return messages["half"]
        else:
            return messages["different"]

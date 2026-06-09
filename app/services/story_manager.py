"""
Story Manager — 마에스트로 지휘자
- 등장인물 현재 상태 (목적·가치관·감정[희노애락 0-100]·관계[호의/악의/신뢰/두려움 0-100]·비밀) 관리
- 세계 상태 (구조화 시간·사건 진행 단계 0-6·활성/완료/가능 사건 목록) 관리
- 연속 선택 보정 (보수적: 리스크 증가, 진보적: 변화 감소)
- 게임 종료 시 원작 일치율 계산
"""
import logging

logger = logging.getLogger(__name__)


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
MENTAL_KEYS = ("평온", "이성", "의지")       # 스트레스-평온 / 광기-이성 / 무기력-의지
PHYSICAL_KEYS = ("체력", "피로", "부상")     # 0:나쁨 ~ 100:좋음

STAGE_NAMES = ["미발생", "도입", "전개", "위기", "절정", "결론", "종료"]

_STAT_DEFAULTS = {
    "emotion": {k: 50 for k in EMOTION_KEYS},
    "mental": {"평온": 50, "이성": 100, "의지": 100},
    "physical": {"체력": 100, "피로": 100, "부상": 100},
}
_STAT_KEYS = {
    "emotion": EMOTION_KEYS,
    "mental": MENTAL_KEYS,
    "physical": PHYSICAL_KEYS,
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

# 감정 stat 영문 별칭 → char_states emotion dict 키
_EMOTION_STAT_MAP = {
    "joy": "희", "anger": "노", "sadness": "애", "pleasure": "락",
}


def _get_stat_value(char_state: dict, stat: str) -> int | None:
    """char_state에서 stat 값을 조회. 추적되지 않는 stat은 None 반환."""
    emotion = char_state.get("emotion", {})
    mapped = _EMOTION_STAT_MAP.get(stat)
    if mapped is not None:
        return emotion.get(mapped)
    if stat in emotion:
        return emotion.get(stat)
    mental = char_state.get("mental", {})
    if stat in mental:
        return mental.get(stat)
    physical = char_state.get("physical", {})
    if stat in physical:
        return physical.get(stat)
    return None


def _check_trigger_conditions(
    triggers: dict,
    events_state: dict,
    char_states: dict,
    active_chars: set,
    name_to_id: dict | None = None,
) -> bool:
    """AND 조건으로 모든 서버 사이드 트리거 조건을 검사.

    triggers의 character_name/char_a/char_b는 콘텐츠 데이터(이름 기반)이므로,
    character_id로 키가 바뀐 char_states를 조회하기 전에 name_to_id로 변환한다.
    character_name/char_a/char_b가 비어있으면 '누군가(anyone)' 조건으로 간주하여
    무대 위 등장자(active_chars) 중 조건을 만족하는 대상이 하나라도 있으면 통과시킨다.
    """
    name_to_id = name_to_id or {}
    for cond in triggers.get("event_stages", []):
        actual_stage = events_state.get(cond.get("event_id", ""), {}).get("stage", 0)
        min_s = cond.get("min_stage", 0)
        max_s = cond.get("max_stage", 6)
        if not (min_s <= actual_stage <= max_s):
            return False

    for cond in triggers.get("character_states", []):
        name = cond.get("character_name", "")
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

        if name:
            if _state_ok(name_to_id.get(name, name)) is False:
                return False
        elif not any(_state_ok(name_to_id.get(n, n)) for n in active_chars):
            return False  # anyone: 무대 위 등장자 중 조건을 만족하는 대상이 없음

    _REL_EN_KO = {"affection": "호의", "hostility": "악의", "trust": "신뢰", "fear": "두려움"}
    for cond in triggers.get("character_relations", []):
        char_a = cond.get("char_a") or ""
        char_b = cond.get("char_b") or ""
        relation = cond.get("relation")
        if relation is None:
            continue  # 필수 필드 누락 시 해당 조건은 건너뜀

        relation = _REL_EN_KO.get(relation, relation)
        min_v = cond.get("min_value")
        max_v = cond.get("max_value")

        def _rel_ok(id_a: str, id_b: str) -> bool:
            rel = char_states.get(id_a, {}).get("relationships", {}).get(id_b, {})
            actual = rel.get(relation, 0) if isinstance(rel, dict) else 0
            if min_v is not None and actual < min_v:
                return False
            if max_v is not None and actual > max_v:
                return False
            return True

        if char_a and char_b:
            if not _rel_ok(name_to_id.get(char_a, char_a), name_to_id.get(char_b, char_b)):
                return False
        else:
            # char_a/char_b 중 하나 이상이 비어있으면 anyone: 무대 위 등장자 중
            # 조건을 만족하는 (주체, 대상) 쌍이 하나라도 있으면 통과
            active_ids = [name_to_id.get(n, n) for n in active_chars]
            ids_a = [name_to_id.get(char_a, char_a)] if char_a else active_ids
            ids_b = [name_to_id.get(char_b, char_b)] if char_b else active_ids
            if not any(_rel_ok(ia, ib) for ia in ids_a for ib in ids_b if ia != ib):
                return False

    for char_name in triggers.get("required_characters", []):
        if char_name not in active_chars:
            return False

    for char_name in triggers.get("forbidden_characters", []):
        if char_name in active_chars:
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


class StoryManager:

    # ── 초기화 ──────────────────────────────────

    def init_char_states(
        self,
        characters: list[dict],
        initial_relations: list[dict] | None = None,
    ) -> dict:
        ids = [char.get("character_id", "unknown") for char in characters]
        char_states: dict = {}
        for char in characters:
            static = char.get("static") or {}
            cid = char.get("character_id", "unknown")
            is_protagonist = char.get("is_protagonist", False)
            init = char.get("initial_state") or {}
            char_states[cid] = {
                "is_protagonist": is_protagonist,
                # 동적 행동 (게임 중 AI가 생성/갱신)
                "goals": "",
                "plans": "",
                "name_revealed": bool(static.get("name_revealed", True)),
                # 변경정보 — initial_state 추출값이 있으면 사용, 없으면 기본값
                "location": {
                    "region": init.get("region") or "",
                    "place": init.get("place") or "",
                },
                "appearance": {
                    "outfit": init.get("outfit") or "",
                    "hair": init.get("hair") or "",
                },
                "emotion": {k: 50 for k in EMOTION_KEYS},
                "mental": {"평온": 50, "이성": 50, "의지": 50},
                "physical": {"체력": 100, "피로": 100, "부상": 100},
                "relationships": {
                    other: {"호의": 0, "악의": 0, "신뢰": 0, "두려움": 0}
                    for other in ids if other != cid
                },
                "revealed_secrets": [],
            }

        if initial_relations:
            name_to_id = {
                (c.get("static") or {}).get("name", ""): c.get("character_id", "")
                for c in characters
                if (c.get("static") or {}).get("name")
            }
            for rel in initial_relations:
                # char_a/char_b = 정규화된 이름으로 저장됨 → 런타임에 char_id로 변환
                id_a = name_to_id.get(rel.get("char_a", ""))
                id_b = name_to_id.get(rel.get("char_b", ""))
                if id_a in char_states and id_b in char_states[id_a]["relationships"]:
                    char_states[id_a]["relationships"][id_b] = {
                        "호의": rel.get("affection", 0),
                        "악의": rel.get("hostility", 0),
                        "신뢰": rel.get("trust", 0),
                        "두려움": rel.get("fear", 0),
                    }

        return char_states

    def init_world_state(self, events: list[dict], initial_world: dict | None = None) -> dict:
        """사건 목록을 기반으로 월드 상태 초기화. 도입부(첫 번째 사건)는 stage 1로 즉시 활성화.

        initial_world: evt_001의 world_state (era/period/date/time_of_day/region/place)를 초기값으로 사용.
        """
        intro_id = events[0]["event_id"] if events else None
        events_state = {
            e["event_id"]: {
                "stage": 1.0 if e["event_id"] == intro_id else 0.0,
                "stage_summary": "",
                "similarity": 0.0,
                "onstage_characters": 
                    e.get("onstage_characters", [])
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
            "active_event_ids": [intro_id] if intro_id else [],
            "finished_event_ids": [],
            "possible_event_ids": [intro_id] if intro_id else [],
        }

    def compute_possible_events(
        self,
        events: list[dict],
        world_state: dict,
        char_states: dict,
        name_to_id: dict | None = None,
    ) -> list[str]:
        """
        서버 사이드 AND 조건으로 가능한 사건 목록을 계산.
        체크 대상: event_stages, character_states, character_relations,
                  required_characters, forbidden_characters
        미사용: event_results, character_locations, current_time (서버 사이드 미지원)
        정렬: priority 오름차순 → 조건 수 많은 순 (안정 정렬)
        """
        events_state = world_state.get("events", {})
        active_ids = set(world_state.get("active_event_ids", []))

        event_map = {e.get("event_id", ""): e for e in events}
        active_chars: set[str] = set()
        for eid in active_ids:
            ev = event_map.get(eid, {})
            ev_state = events_state.get(eid, {})
            onstage = ev_state.get("onstage_characters", [])
            active_chars.update(onstage)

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
                triggers, events_state, char_states, active_chars, name_to_id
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

    def apply_state_changes(
        self,
        layer2: dict,
        state_changes: dict,
        events: list[dict] | None = None,
        characters: list[dict] | None = None,
        estimated_change: int = 10,
        estimated_risk: int = 10,
        actor_id: str | None = None,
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
          "event_updates": { "evt_001": { "stage_delta": 1 } },
          "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
          "current_place": "..."
        }
        가능한 사건 목록(possible_event_ids)은 서버 사이드에서 자동 계산됨.
        stage_delta가 있는 경우 events 파라미터로 재계산됨.

        characters: 트리거 조건(이름 기반)을 char_states(character_id 키)에 매칭하기 위한
        name_to_id 변환에 사용.
        """

        logger.debug("  [INIT_CHECK] 파라미터 events 개수: %s", len(events) if events else 'None')

        if state_changes is None:
            state_changes = {}

        name_to_id = build_name_to_id(characters or [])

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

        # ── 캐릭터 상태 ────────────────────────────────────────
        for cid, changes in state_changes.get("char_states", {}).items():
            if cid not in char_states:
                char_states[cid] = {
                    "values": "",
                    "emotion": {k: 50 for k in EMOTION_KEYS},
                    "relationships": {},
                    "revealed_secrets": [],
                }
            state = char_states[cid]

            _apply_stat_delta(changes, state, "emotion_delta", "emotion", multiplier)
            _apply_stat_delta(changes, state, "mental_delta", "mental", multiplier)
            _apply_stat_delta(changes, state, "physical_delta", "physical", multiplier)

            location = changes.get("location", {})
            if location:
                cur_loc = state.get("location", {"region": "", "place": ""})
                if location.get("region") is not None:
                    cur_loc["region"] = location["region"]
                if location.get("place") is not None:
                    cur_loc["place"] = location["place"]
                state["location"] = cur_loc

            appearance = changes.get("appearance", {})
            if appearance:
                cur_app = state.get("appearance", {"outfit": "", "hair": ""})
                if appearance.get("outfit") is not None:
                    cur_app["outfit"] = appearance["outfit"]
                if appearance.get("hair") is not None:
                    cur_app["hair"] = appearance["hair"]
                state["appearance"] = cur_app

            rel_delta = changes.get("relationship_delta", {})
            if rel_delta:
                rels = state.get("relationships", {})
                for other_id, delta in rel_delta.items():
                    current = rels.get(other_id, {"호의": 0, "악의": 0, "신뢰": 0, "두려움": 0})
                    for key in ("호의", "악의", "신뢰", "두려움"):
                        if key in delta:
                            current[key] = max(0, min(100, current.get(key, 0) + round(delta[key] * multiplier)))
                    rels[other_id] = current
                state["relationships"] = rels

            for key in ("goals", "plans"):
                if changes.get(key):
                    state[key] = changes[key]
            if changes.get("reveal_secret"):
                secret = changes["reveal_secret"]
                if secret not in state["revealed_secrets"]:
                    state["revealed_secrets"].append(secret)
            if changes.get("reveal_name"):
                state["name_revealed"] = True

        # ── 사건 단계 ───────────────────────────────────────────
        # individual_activity_allowed 환경에서 actor_id가 있으면 actor별 event 목록 사용
        _actor_state = layer2.get("party_states", {}).get(actor_id) if actor_id else None
        events_state = world_state.get("events", {})  # stage는 항상 공유
        # if _actor_state is not None:
        #     active_event_ids: list = list(_actor_state.get("active_event_ids", []))
        #     finished_event_ids: list = world_state.get("finished_event_ids", [])
        #     possible_event_ids: list = list(_actor_state.get("possible_event_ids", []))
        # else:
        active_event_ids = world_state.get("active_event_ids", [])
        finished_event_ids = world_state.get("finished_event_ids", [])
        possible_event_ids = world_state.get("possible_event_ids", [])

        stage_advances: list[tuple[str, int, int]] = []
        event_map = {e.get("event_id", ""): e for e in (events or [])}

        # ── 함수 시작 시점 상태 로깅 ─────────────────
        logger.debug(
            "  [START_CHECK] actor_id='%s' | possible_event_ids=%s | active_event_ids=%s",
            actor_id, possible_event_ids, active_event_ids
        )

        # ── AI onstage update: 사건별 현재 무대 인물 갱신 ───────────
        for event_id, updates in state_changes.get("event_updates", {}).items():
            if "onstage_characters" not in updates:
                continue
            if event_id not in events_state:
                events_state[event_id] = {
                    "stage": 0.0,
                    "stage_summary": "", "similarity": 0.0,
                }
            events_state[event_id]["onstage_characters"] = updates.get("onstage_characters")

        # ── AI activate: 가능한 사건 → 활성화 ──────────────────
        event_updates = state_changes.get("event_updates", {})

        for event_id, updates in event_updates.items():
            is_activate_requested = updates.get("activate")
            is_in_possible = event_id in possible_event_ids
            
            # AI가 활성화를 요청했으나 실패하는 경우
            if is_activate_requested:
                if not is_in_possible:
                    logger.warning(
                        "  ⚠️ [ACTIVATE_FAILED] AI requested activation for '%s', but it is NOT in possible_event_ids!",
                        event_id
                    )

            if is_activate_requested and is_in_possible:
                if event_id not in events_state:
                    events_state[event_id] = {
                        "stage": 0.0,
                        "stage_summary": "", "similarity": 0.0,
                    }
                ev = events_state[event_id]
                prev_stage = int(ev.get("stage", 0.0))
                ev["stage"] = 1.0
                possible_event_ids.remove(event_id)
                if event_id not in active_event_ids:
                    active_event_ids.append(event_id)
                    logger.debug("  🚀 [ACTIVATE_SUCCESS] event_id='%s' is now ACTIVE", event_id)
                stage_advances.append((event_id, prev_stage, 1))

        # ── 사건 단계 진행: primary 사건을 estimated_risk만큼 진행 ──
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
            logger.debug("  selected_primary_id='%s'", primary_id)
            
            ev = events_state.get(primary_id)
            if ev is not None:
                primary_event = event_map.get(primary_id) or {}
                finished_threshold = primary_event.get("max_stage", 5) + 1
                current = ev.get("stage", 1.0)
                
                new = round(min(float(finished_threshold), current + stage_inc), 4)
                prev_int, new_int = int(current), int(new)
                
                # 실제 반영되는 값 모니터링
                logger.debug(
                    "  stage_applied: primary_id='%s' | transition=%.4f -> %.4f", 
                    primary_id, current, new
                )
                
                ev["stage"] = new

                if new_int > prev_int:
                    for crossed in range(prev_int + 1, new_int + 1):
                        stage_advances.append((primary_id, crossed - 1, crossed))
                        logger.debug(
                            "  🚀 stage_crossed: primary_id='%s' | %d -> %d", 
                            primary_id, crossed - 1, crossed
                        )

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
                # [ERROR] active 목록에는 있지만 상태 구조체가 누락된 심각한 상황
                logger.error("  missing_state: active primary_id='%s' is not in events_state", primary_id)
        else:
            logger.debug("  no_active_primary_event | active_event_ids is empty")

        # ── 시간/장소 ────────────────────────────────────────────
        # actor_id가 있고 party_states가 있으면 해당 actor 전용 상태에 반영
        _time_target = world_state
        if actor_id and layer2.get("party_states", {}).get(actor_id) is not None:
            _time_target = layer2["party_states"][actor_id]

        ct = state_changes.get("current_time")
        if ct:
            if isinstance(ct, dict):
                cur = _time_target.get("current_time", {})
                _time_target["current_time"] = _merge_time(
                    cur if isinstance(cur, dict) else {}, ct
                )
            elif isinstance(ct, str):
                _time_target["current_time"] = {"year": "", "date": "", "day_of_week": "", "time_period": ct}

        cs = state_changes.get("current_site")
        if isinstance(cs, dict):
            _time_target["current_site"] = _merge_site(
                _time_target.get("current_site") or {}, cs
            )

        world_state["events"] = events_state
        world_state["finished_event_ids"] = finished_event_ids

        # stage 전환 또는 시간/장소 변경 시 possible_event_ids 재계산
        if events is not None and stage_advances:
            possible_event_ids = self.compute_possible_events(
                events, world_state, char_states, name_to_id
            )

        if _actor_state is not None:
            # individual_activity_allowed: actor별 active/possible 업데이트
            _actor_state["active_event_ids"] = active_event_ids
            _actor_state["possible_event_ids"] = possible_event_ids
        else:
            world_state["active_event_ids"] = active_event_ids
            world_state["possible_event_ids"] = possible_event_ids

        layer2["char_states"] = char_states
        layer2["world_state"] = world_state

        return stage_advances

    # ── 원작 일치율 계산 ───────────────────────────

    def calculate_match_rate(self, layer2: dict, content_private: dict) -> dict:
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
            "message": self._match_rate_message(match_rate),
        }

    def _match_rate_message(self, rate: float) -> str:
        if rate >= 90:
            return "원작을 거의 완벽하게 재현했습니다! 놀라운 이야기 감각이에요."
        elif rate >= 70:
            return "원작과 꽤 비슷하게 흘러갔네요! 이야기 감각이 뛰어나요."
        elif rate >= 50:
            return "원작과 절반 정도 일치했어요. 당신만의 이야기가 만들어졌군요."
        else:
            return "원작과 많이 달라졌어요. 완전히 새로운 이야기를 만들었네요!"

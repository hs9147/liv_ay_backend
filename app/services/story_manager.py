"""
Story Manager — 마에스트로 지휘자
- 등장인물 현재 상태 (목적·가치관·감정[희노애락 0-100]·관계[호의/악의 0-100]·비밀) 관리
- 세계 상태 (구조화 시간·사건 진행 단계 0-6·활성/완료/가능 사건 목록) 관리
- 연속 선택 보정 (보수적: 리스크 증가, 진보적: 변화 감소)
- 게임 종료 시 원작 일치율 계산
"""
import logging

logger = logging.getLogger(__name__)

RISK_MODIFIER_CAP = 3.0
RISK_MODIFIER_FACTOR = 1.5
CHANGE_MODIFIER_FLOOR = 0.34
CHANGE_MODIFIER_FACTOR = 0.85

EMOTION_KEYS = ("희", "노", "애", "락")

STAGE_NAMES = ["미시작", "도입", "전개", "위기", "절정", "결말", "종료"]


class StoryManager:

    # ── 초기화 ──────────────────────────────────

    def init_char_states(
        self,
        characters: list[dict],
        character_relationships: list[dict] | None = None,
    ) -> dict:
        names = [
            ((char.get("static") or char.get("external", {})).get("name") or char.get("character_id", "unknown"))
            for char in characters
        ]
        char_states: dict = {}
        for char in characters:
            static = char.get("static") or char.get("external", {})
            behavioral = char.get("behavioral") or {}
            dynamic = char.get("dynamic") or char.get("internal", {})
            name = static.get("name") or char.get("character_id", "unknown")
            char_states[name] = {
                "purpose": behavioral.get("goals") or behavioral.get("purpose") or dynamic.get("purpose", ""),
                "values": behavioral.get("values") or dynamic.get("values", ""),
                "emotion": {k: 50 for k in EMOTION_KEYS},
                "relationships": {
                    other: {"호의": 0, "악의": 0}
                    for other in names if other != name
                },
                "revealed_secrets": [],
            }

        if character_relationships:
            for rel in character_relationships:
                char_a = rel.get("char_a", "")
                char_b = rel.get("char_b", "")
                affection = rel.get("affection", rel.get("favor", 50))
                hostility = rel.get("hostility", 0)
                if char_a in char_states and char_b in char_states[char_a]["relationships"]:
                    char_states[char_a]["relationships"][char_b] = {"호의": affection, "악의": hostility}
                if char_b in char_states and char_a in char_states[char_b]["relationships"]:
                    char_states[char_b]["relationships"][char_a] = {"호의": affection, "악의": hostility}

        return char_states

    def init_world_state(self, events: list[dict]) -> dict:
        """사건 목록을 기반으로 월드 상태 초기화"""
        return {
            "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
            "current_place": "",
            "events": {
                e["event_id"]: {
                    "stage": 0,
                    "stage_summaries": [],
                    "result_summary": "",
                    "similarity": 0.0,
                }
                for e in events
            },
            "active_event_ids": [],
            "finished_event_ids": [],
            "possible_event_ids": [],
        }

    # ── 연속 선택 보정 ────────────────────────────

    def update_consecutive(self, layer2: dict, choice_type: str | None) -> dict:
        consecutive = layer2.get("consecutive", {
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

        layer2["consecutive"] = consecutive
        return consecutive

    # ── 상태 변화 적용 ────────────────────────────

    def apply_state_changes(self, layer2: dict, state_changes: dict) -> list[tuple[str, int, int]]:
        """
        AI가 반환한 state_changes를 Layer2State에 반영.
        반환: [(event_id, prev_stage, new_stage)] — 단계가 오른 사건 목록 (stage summary 생성용)

        state_changes 형식:
        {
          "char_states": { "캐릭터이름": { "emotion_delta": {...}, "relationship_delta": {...}, ... } },
          "event_updates": { "evt_001": { "stage_delta": 1 } },
          "possible_event_ids": ["evt_002"],
          "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
          "current_place": "..."
        }
        """
        if not state_changes:
            return []

        char_states = layer2.get("char_states", {})
        world_state = layer2.get("world_state", {
            "current_time": {"year": "", "date": "", "day_of_week": "", "time_period": ""},
            "current_place": "",
            "events": {},
            "active_event_ids": [],
            "finished_event_ids": [],
            "possible_event_ids": [],
        })

        # ── 캐릭터 상태 ────────────────────────────────────────
        for name, changes in state_changes.get("char_states", {}).items():
            if name not in char_states:
                char_states[name] = {
                    "purpose": "", "values": "",
                    "emotion": {k: 50 for k in EMOTION_KEYS},
                    "relationships": {},
                    "revealed_secrets": [],
                }
            state = char_states[name]

            emotion_delta = changes.get("emotion_delta", {})
            if emotion_delta:
                emotion = state.get("emotion", {})
                if isinstance(emotion, int):
                    emotion = {k: emotion for k in EMOTION_KEYS}
                for key in EMOTION_KEYS:
                    if key in emotion_delta:
                        emotion[key] = max(0, min(100, emotion.get(key, 50) + emotion_delta[key]))
                state["emotion"] = emotion

            rel_delta = changes.get("relationship_delta", {})
            if rel_delta:
                rels = state.get("relationships", {})
                if isinstance(rels, (int, float)):
                    rels = {}
                for other_name, delta in rel_delta.items():
                    current = rels.get(other_name, {"호의": 0, "악의": 0})
                    if isinstance(current, (int, float)):
                        current = {"호의": max(0, min(100, 50 + int(current))), "악의": 0}
                    if isinstance(delta, dict):
                        if "호의" in delta:
                            current["호의"] = max(0, min(100, current.get("호의", 50) + delta["호의"]))
                        if "악의" in delta:
                            current["악의"] = max(0, min(100, current.get("악의", 0) + delta["악의"]))
                    else:
                        current["호의"] = max(0, min(100, current.get("호의", 50) + int(delta)))
                    rels[other_name] = current
                state["relationships"] = rels

            if changes.get("purpose"):
                state["purpose"] = changes["purpose"]
            if changes.get("values"):
                state["values"] = changes["values"]
            if changes.get("reveal_secret"):
                secret = changes["reveal_secret"]
                if secret not in state["revealed_secrets"]:
                    state["revealed_secrets"].append(secret)

        # ── 사건 단계 ───────────────────────────────────────────
        events_state = world_state.get("events", {})
        active_event_ids: list = world_state.get("active_event_ids", [])
        finished_event_ids: list = world_state.get("finished_event_ids", [])
        possible_event_ids: list = world_state.get("possible_event_ids", [])

        stage_advances: list[tuple[str, int, int]] = []

        for event_id, updates in state_changes.get("event_updates", {}).items():
            if event_id not in events_state:
                events_state[event_id] = {
                    "stage": 0, "stage_summaries": [], "result_summary": "", "similarity": 0.0,
                }
            ev = events_state[event_id]
            stage_delta = updates.get("stage_delta", 0)
            if stage_delta:
                prev_stage = ev.get("stage", 0)
                new_stage = max(0, min(6, prev_stage + stage_delta))
                if new_stage != prev_stage:
                    ev["stage"] = new_stage
                    stage_advances.append((event_id, prev_stage, new_stage))

                    if new_stage >= 1 and new_stage < 6 and event_id not in active_event_ids:
                        active_event_ids.append(event_id)
                    if new_stage == 6:
                        if event_id in active_event_ids:
                            active_event_ids.remove(event_id)
                        if event_id not in finished_event_ids:
                            finished_event_ids.append(event_id)
                    if event_id in possible_event_ids:
                        possible_event_ids.remove(event_id)

        # AI가 가능한 사건 목록을 제안한 경우
        for eid in state_changes.get("possible_event_ids", []):
            if (eid not in possible_event_ids
                    and eid not in active_event_ids
                    and eid not in finished_event_ids):
                possible_event_ids.append(eid)

        # ── 시간/장소 ────────────────────────────────────────────
        ct = state_changes.get("current_time")
        if ct:
            if isinstance(ct, dict):
                cur = world_state.get("current_time", {})
                if not isinstance(cur, dict):
                    cur = {}
                cur.update({k: v for k, v in ct.items() if k in ("year", "date", "day_of_week", "time_period")})
                world_state["current_time"] = cur
            elif isinstance(ct, str):
                world_state["current_time"] = {"year": "", "date": "", "day_of_week": "", "time_period": ct}

        if state_changes.get("current_place"):
            world_state["current_place"] = state_changes["current_place"]

        world_state["events"] = events_state
        world_state["active_event_ids"] = active_event_ids
        world_state["finished_event_ids"] = finished_event_ids
        world_state["possible_event_ids"] = possible_event_ids
        layer2["char_states"] = char_states
        layer2["world_state"] = world_state

        return stage_advances

    # ── 원작 일치율 계산 ───────────────────────────

    def calculate_match_rate(self, layer2: dict, content_private: dict) -> dict:
        """
        게임 종료 시 원작과의 일치율 계산.
        = 핵심 사건 진행률(70%) + 캐릭터 활성도(30%)
        핵심 사건: priority >= 2 (중요/핵심), stage >= 5 (결말/종료) 시 달성
        """
        events = content_private.get("events", [])
        key_events = [e for e in events if e.get("priority", e.get("is_key_event") and 2 or 1) >= 2]

        world_state = layer2.get("world_state", {})
        events_state = world_state.get("events", {})

        if key_events:
            triggered = sum(
                1 for e in key_events
                if events_state.get(e["event_id"], {}).get("stage", 0) >= 5
            )
            key_event_similarity = round(triggered / len(key_events) * 100, 1)
        else:
            key_event_similarity = 50.0

        char_states = layer2.get("char_states", {})
        if char_states:
            scores = []
            for state in char_states.values():
                emotion = state.get("emotion", {})
                if isinstance(emotion, dict) and emotion:
                    avg_deviation = sum(abs(v - 50) for v in emotion.values()) / len(emotion)
                    emo_score = min(100.0, avg_deviation * 2)
                elif isinstance(emotion, int):
                    emo_score = min(100.0, abs(emotion - 50) * 2)
                else:
                    emo_score = 50.0

                rels = state.get("relationships", {})
                if isinstance(rels, dict) and rels:
                    rel_scores = []
                    for v in rels.values():
                        if isinstance(v, dict):
                            favor_dev = abs(v.get("호의", 50) - 50)
                            hostility_val = v.get("악의", 0)
                            rel_scores.append(min(100.0, favor_dev + hostility_val))
                        elif isinstance(v, (int, float)):
                            rel_scores.append(min(100.0, abs(v)))
                    rel_score = min(100.0, sum(rel_scores) / len(rel_scores)) if rel_scores else 50.0
                elif isinstance(rels, (int, float)):
                    rel_score = min(100.0, abs(rels))
                else:
                    rel_score = 50.0

                scores.append((emo_score + rel_score) / 2)
            character_consistency = round(sum(scores) / len(scores), 1)
        else:
            character_consistency = 50.0

        match_rate = round(key_event_similarity * 0.7 + character_consistency * 0.3, 1)

        return {
            "match_rate": match_rate,
            "key_event_similarity": key_event_similarity,
            "character_consistency": character_consistency,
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

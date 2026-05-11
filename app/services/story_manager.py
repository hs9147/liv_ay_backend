"""
Story Manager — 마에스트로 지휘자
- 등장인물 현재 상태 (목적·가치관·감정·관계·비밀) 관리
- 세계 상태 (시간·사건 진행 단계·사건 발생여부) 관리
- 연속 선택 보정 (보수적: 리스크 증가, 진보적: 변화 감소)
- 게임 종료 시 원작 일치율 계산
"""
import logging

logger = logging.getLogger(__name__)

RISK_MODIFIER_CAP = 2.0
RISK_MODIFIER_FACTOR = 1.5
CHANGE_MODIFIER_FLOOR = 0.25
CHANGE_MODIFIER_FACTOR = 0.85


class StoryManager:

    # ── 초기화 ────────────────────────────────────────────

    def init_char_states(self, characters: list[dict]) -> dict:
        """
        등장인물 현재 상태 초기화.
        목적·가치관은 캐릭터 정의에서 가져오고, 감정·관계는 50으로 시작.
        """
        char_states: dict = {}
        for char in characters:
            ext = char.get("external", {})
            intr = char.get("internal", {})
            name = ext.get("name") or char.get("character_id", "unknown")
            char_states[name] = {
                "purpose": intr.get("purpose", ""),
                "values": intr.get("values", ""),
                "emotion": 50,
                "relationship": 50,
                "revealed_secrets": [],
            }
        return char_states

    def init_world_state(self, events: list[dict]) -> dict:
        """사건 목록을 기반으로 월드 상태 초기화"""
        return {
            "current_time": "",
            "event_progress": {e["event_id"]: 0 for e in events},
            "event_flags": {e["event_id"]: False for e in events},
        }

    # ── 연속 선택 보정 ────────────────────────────────────

    def update_consecutive(self, layer2: dict, choice_type: str | None) -> dict:
        """
        선택 타입에 따라 연속 보정 업데이트.
        - 보수적 연속: risk_modifier *= 1.5 (cap 2.0, 실효 리스크 max 30%)
        - 진보적 연속: change_modifier *= 0.85 (floor 0.25, 실효 변화 min 5)
        - 타입 바뀌거나 custom: 모두 1.0으로 리셋
        """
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

    # ── 상태 변화 적용 ────────────────────────────────────

    def apply_state_changes(self, layer2: dict, state_changes: dict) -> None:
        """
        AI가 반환한 state_changes를 Layer2State에 반영.
        state_changes 형식:
        {
          "char_states": {
            "캐릭터이름": {
              "emotion_delta": int,
              "relationship_delta": int,
              "purpose": str (변경시만),
              "values": str (변경시만),
              "reveal_secret": str (해당시만)
            }
          },
          "event_updates": {
            "evt_001": {"progress_delta": int, "completed": bool}
          },
          "current_time": str
        }
        """
        if not state_changes:
            return

        char_states = layer2.get("char_states", {})
        world_state = layer2.get("world_state", {
            "current_time": "", "event_progress": {}, "event_flags": {},
        })

        for name, changes in state_changes.get("char_states", {}).items():
            if name not in char_states:
                char_states[name] = {
                    "purpose": "", "values": "",
                    "emotion": 50, "relationship": 50,
                    "revealed_secrets": [],
                }
            state = char_states[name]

            if "emotion_delta" in changes:
                state["emotion"] = max(0, min(100, state["emotion"] + changes["emotion_delta"]))
            if "relationship_delta" in changes:
                state["relationship"] = max(0, min(100, state["relationship"] + changes["relationship_delta"]))
            if changes.get("purpose"):
                state["purpose"] = changes["purpose"]
            if changes.get("values"):
                state["values"] = changes["values"]
            if changes.get("reveal_secret"):
                secret = changes["reveal_secret"]
                if secret not in state["revealed_secrets"]:
                    state["revealed_secrets"].append(secret)

        event_progress = world_state.get("event_progress", {})
        event_flags = world_state.get("event_flags", {})

        for event_id, updates in state_changes.get("event_updates", {}).items():
            if "progress_delta" in updates:
                event_progress[event_id] = max(
                    0, event_progress.get(event_id, 0) + updates["progress_delta"]
                )
            if updates.get("completed", False):
                event_flags[event_id] = True

        if state_changes.get("current_time"):
            world_state["current_time"] = state_changes["current_time"]

        world_state["event_progress"] = event_progress
        world_state["event_flags"] = event_flags
        layer2["char_states"] = char_states
        layer2["world_state"] = world_state

    # ── 원작 일치율 계산 ──────────────────────────────────

    def calculate_match_rate(self, layer2: dict, content_private: dict) -> dict:
        """
        게임 종료 시 원작과의 일치율 계산 (재미 요소, 참고용).
        = (핵심 사건 전개 유사도 + 캐릭터 일관성) / 2
        """
        events = content_private.get("events", [])
        key_events = [e for e in events if e.get("is_key_event", False)]

        if key_events:
            event_flags = layer2.get("world_state", {}).get("event_flags", {})
            triggered = sum(1 for e in key_events if event_flags.get(e["event_id"], False))
            key_event_similarity = round(triggered / len(key_events) * 100, 1)
        else:
            key_event_similarity = 50.0

        char_states = layer2.get("char_states", {})
        if char_states:
            scores = []
            for state in char_states.values():
                rel = state.get("relationship", 50)
                emo = state.get("emotion", 50)
                scores.append(((100 - abs(rel - 50)) + (100 - abs(emo - 50))) / 2)
            character_consistency = round(sum(scores) / len(scores), 1)
        else:
            character_consistency = 50.0

        match_rate = round((key_event_similarity + character_consistency) / 2, 1)

        return {
            "match_rate": match_rate,
            "key_event_similarity": key_event_similarity,
            "character_consistency": character_consistency,
            "message": self._match_rate_message(match_rate),
        }

    def _match_rate_message(self, rate: float) -> str:
        if rate >= 90:
            return "원작을 거의 완벽하게 재현했습니다! 놀라운 통찰력이에요."
        elif rate >= 70:
            return "원작과 꽤 비슷하게 흘러갔네요! 이야기 감각이 뛰어나요."
        elif rate >= 50:
            return "원작과 절반 정도 일치했어요. 당신만의 이야기가 만들어졌군요."
        else:
            return "원작과 많이 달라졌어요. 완전히 새로운 이야기를 만들었네요!"

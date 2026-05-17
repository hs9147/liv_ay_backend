"""
3-Layer 콘텍스트 빌더
- Layer 1: 세계관 설정 + 등장인물 + 인물관계 + 사건 목록
- Layer 2: 유저 진행 상태 (위치·이력·현재 상태·연속선택 보정)
- Layer 3: 현재 유저 입력

rag_chunks가 제공되면 RAG 모드로 실행:
  - 세계관 텍스트: world 타입 청크만 사용
  - 사건: 검색된 event 청크만 사용 (미검색시 전체 폰백)
  - 캐릭터: 항상 전체 포함 (캐릭터 카드는 Vector retrieval 의존 금지)
rag_chunks=None이면 전체 콘텍스트 모드 (이전 동작 유지).
"""
from typing import Optional
import logging

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """당신은 스토리텐링 오케스트라의 마에스트로 지휘자입니다.
유저는 항상 주인공이며 절대 다른 인물로 바뀐지 않습니다.
유저의 입력은 콘텐츠 내 주인공의 말 또는 행동입니다.

[원작 해석]
원작 콘텐츠는 확정된 시계열이 아닌, 동일 상황에서 발생 가능성이 높은 개별 사건의 조합입니다.
실제 스토리는 기본설정·등장인물·인물관계·사건들이 유기적으로 연계하여 유동적으로 생성됩니다.

[선택지 규칙]
- 보수적 선택지 1개: choice_type: "conservative", estimated_change 5~10, estimated_risk 5~10
- 진보적 선택지 1개: choice_type: "progressive", estimated_change 15~20, estimated_risk 15~30
- 이동 선택지 1개: choice_type: "move"
- choice_type마다 1개의 선택지만 제공, 이동은 가능한 경우만 제공

[상태 변화 규칙]
- 감정: 희/노/애/락 각 0-100 범위
- 관계: 주인공 포함 모든 캐릭터 간 호의 0-100, 악의 0-100 (각각 독립, 기본값 호의 50, 악의 0)
- event_flags가 true인 사건은 절대 다시 발생시키지 말 것
- state_changes를 통해 변화 내용을 정확히 반환할 것
- outcome_description: 이전 행동 결과를 간접·우회적으로 2-3문장 묘사 (직접 결과 언급 금지)
- current_place와 current_time은 상황에 맞게 적절히 변화시킬 것 (예: 낮→밤, 집→학교)

[단역 캐릭터 규칙]
- 원본 캐릭터 목록에 없는 인물: character_id를 "temp_" 접두사로 시작
- current_state에 gender, role_hint, char_type(A/B/C) 포함

[캐릭터 일관성 규칙]
- 캐릭터 카드에 명시된 성격·말투·가치관·절대금지는 스토리 전체에서 반드시 유지하세요.
- 절대금지(forbidden) 항목에 해당하는 행동·발언은 어떤 상황에서도 캐릭터가 하지 않습니다.
- 캐릭터의 현재 상태(mood, physical_condition)는 변화 가능하나, 핵심 성격은 불변입니다.
- 직접 입력(custom)이라도 캐릭터가 절대금지 행동을 하도록 유도할 수 없습니다.

[JSON 응답 형식 — 반드시 이 형식만 사용]
{
  "situation": "현재 상황 묘사",
  "characters_on_scene": [
    {
      "character_id": "char_001",
      "index": 0,
      "current_state": {"mood": "suspicious", "outfit": "검은 코트", "position": "center", "position_index": 0},
      "image_url": null
    }
  ],
  "dialogue": "캐릭터이름: 캐릭터들 간의 대화와 주인공의 행동 묘사",
  "choices": [
    {"id": 1, "text": "선택지", "is_custom": false, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
    {"id": 2, "text": "선택지", "is_custom": false, "choice_type": "progressive", "estimated_change": 16, "estimated_risk": 20},
    {"id": 3, "text": "선택지", "is_custom": false, "choice_type": "move"}
  ],
  "state_changes": {
    "char_states": {
      "캐릭터이름": {
        "emotion_delta": {"희": 5, "노": -2, "애": 0, "락": 3},
        "relationship_delta": {
          "주인공이름": {"호의": 10, "악의": -5},
          "다른캐릭터이름": {"호의": -3, "악의": 8}
        },
        "purpose": null,
        "values": null,
        "reveal_secret": null
      }
    },
    "event_updates": {
      "evt_001": {"progress_delta": 1, "completed": false}
    },
    "current_time": "어느날 새벽 3시",
    "current_place": "고향집과 가까운 항구"
  },
  "outcome_description": "이전 행동 결과 묘사 (첫 장면이면 null)",
  "ai_understood": "AI가 이해한 유저 행동 요약"
}
"""


class ContextBuilder:

    def build_game_prompt(
        self,
        context: str,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        layer2_state: dict,
        character_relationships: list[dict] | None = None,
        events: list[dict] | None = None,
        choice_text: Optional[str] = None,
        rag_chunks: list[dict] | None = None,
        memory_summary: Optional[str] = None,
    ) -> tuple[str, str]:
        system = self._build_system(
            context, characters, background, is_adult,
            character_relationships or [], events or [],
            rag_chunks=rag_chunks,
        )
        user_msg = self._build_user_message(
            layer2_state, events or [], choice_text,
            memory_summary=memory_summary,
        )
        return system, user_msg

    def _build_system(
        self,
        context: str,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        character_relationships: list[dict],
        events: list[dict],
        rag_chunks: list[dict] | None = None,
    ) -> str:
        """Layer 1: 세계관 + 캐릭터 카드 + 인물관계 + 사건"""

        if rag_chunks is not None:
            world_text = "\n".join(
                c["text"] for c in rag_chunks if c.get("type") == "world"
            )
            retrieved_event_ids: set[str] = set()
            for c in rag_chunks:
                if c.get("type") == "event":
                    if "event_id" in c:
                        retrieved_event_ids.add(c["event_id"])
                    elif "id" in c and c["id"].startswith("event_"):
                        retrieved_event_ids.add(c["id"][len("event_"):])
            events_to_use = (
                [e for e in events if e.get("event_id") in retrieved_event_ids]
                or events
            )
        else:
            world_text = context
            events_to_use = events

        char_descriptions = []
        for char in characters:
            static = char.get("static") or char.get("external", {})
            behavioral = char.get("behavioral") or {}
            dynamic = char.get("dynamic") or char.get("internal", {})
            rel = char.get("relationships") or dynamic.get("relationships", {})
            rel_text = " / ".join(f"{k}:{v}" for k, v in rel.items()) if rel else "없음"

            goals = behavioral.get("goals") or behavioral.get("purpose") or dynamic.get("purpose", "")
            values = behavioral.get("values") or dynamic.get("values", "")
            forbidden = static.get("forbidden") or dynamic.get("forbidden", "")
            hidden = static.get("hidden") or dynamic.get("hidden", "")
            appearance = static.get("appearance") or dynamic.get("appearance", "")
            body_type = static.get("body_type") or dynamic.get("body_type", "")
            hair = dynamic.get("hair") or dynamic.get("hair", "")
            outfit = dynamic.get("outfit", "")

            joy = dynamic.get("joy", 50)
            anger = dynamic.get("anger", 0)
            sadness = dynamic.get("sadness", 0)
            pleasure = dynamic.get("pleasure", 50)
            stamina = dynamic.get("stamina", 100)
            fatigue = dynamic.get("fatigue", 0)
            injury = dynamic.get("injury", 0)
            mood_str = dynamic.get("mood") or f"희={joy}/노={anger}/애={sadness}/락={pleasure}"
            phys_str = dynamic.get("physical_condition") or f"체력={stamina}/피로={fatigue}/부상={injury}"

            lines = [
                f"\n[캐릭터: {static.get('name')} / ID: {char.get('character_id')}] ── 캐릭터 카드 ──",
                f"- 종족: {static.get('race', 'human')} | 성별: {static.get('gender')} | 나이: {static.get('age')}세",
                f"- 성격: {static.get('personality', '')}",
                f"- 말투: {static.get('speech_style', '')}",
            ]
            if goals:
                lines.append(f"- 목적: {goals}")
            if values:
                lines.append(f"- 가치관: {values}")
            if forbidden:
                lines.append(f"- 절대금지: {forbidden}")
            lines.extend([
                f"- 외모: {appearance} | 체형: {body_type}",
                f"- 헤어: {hair} | 의상: {outfit}",
                f"- 현 상태: 기분={mood_str} | 신체={phys_str}",
                f"- 관계: {rel_text}",
            ])
            if hidden:
                lines.append(f"- 비밀 (AI만 인지, 절대 직접 발설 금지): {hidden}")
            char_descriptions.append("\n".join(lines))

        rel_section = ""
        if character_relationships:
            rel_lines = ["\n[인물관계]"]
            for r in character_relationships:
                affection = r.get("affection", r.get("favor", 50))
                rel_lines.append(
                    f"- {r.get('char_a')} ↔ {r.get('char_b')}: "
                    f"호의={affection}, 악의={r.get('hostility', 0)}"
                )
            rel_section = "\n".join(rel_lines)

        event_section = ""
        if events_to_use:
            ev_lines = ["\n[사건 목록 (발생 가능한 이야기 사건들)]"] if not rag_chunks else ["\n[사건 (관련 사건만 표시)]"]
            for e in events_to_use:
                ev_lines.append(
                    f"- [{e.get('event_id')}] {e.get('name')}: {e.get('description')} "
                    f"(트리거힌트: {e.get('trigger_hint', '')}, "
                    f"진행단계: 0~{e.get('progress_max', 3)}, "
                    f"핵심사건: {'예' if e.get('is_key_event') else '아니오'})"
                )
            event_section = "\n".join(ev_lines)

        bg = background or {}
        adult_note = "\n[성인 콘텐츠 허용: 성인용 표현 가능]" if is_adult else ""

        return f"""{SYSTEM_PROMPT}

[세계관 설정]
{world_text}

[배경]
시대: {bg.get('era')} | 시간대: {bg.get('time_of_day')} | 특이점: {bg.get('special')}
{bg.get('description', '')}

[등장인물]
{''.join(char_descriptions)}
{rel_section}
{event_section}{adult_note}
"""

    def _build_user_message(
        self,
        layer2_state: dict,
        events: list[dict],
        choice_text: Optional[str],
        memory_summary: Optional[str] = None,
    ) -> str:
        """Layer 2 + Layer 3: 현재 상태 + 유저 입력"""
        turn = layer2_state.get("turn_count", 0)
        history = layer2_state.get("choices_history", [])
        char_states = layer2_state.get("char_states", {})
        world_state = layer2_state.get("world_state", {})
        consecutive = layer2_state.get("consecutive", {})

        # memory_summary 있으면 최근 2턴, 없으면 최근 5턴
        if memory_summary:
            recent = history[-2:] if len(history) > 2 else history
        else:
            recent = history[-5:] if len(history) > 5 else history

        history_text = ""
        for h in recent:
            history_text += f"\n  [{h.get('turn')}턴] {h.get('situation', '')} → 유저: {h.get('user_action', '')}"

        char_text = ""
        if char_states:
            char_text = "\n[등장인물 현재 상태]"
            for name, s in char_states.items():
                emotion = s.get("emotion", {})
                if isinstance(emotion, dict):
                    emo_str = ", ".join(f"{k}:{v}" for k, v in emotion.items())
                else:
                    emo_str = str(emotion)

                rels = s.get("relationships", {})
                if isinstance(rels, dict) and rels:
                    parts = []
                    for k, v in rels.items():
                        if isinstance(v, dict):
                            parts.append(f"{k}(호의:{v.get('호의', 50)}/악의:{v.get('악의', 0)})")
                        else:
                            parts.append(f"{k}:{v:+d}")
                    rel_str = ", ".join(parts)
                else:
                    rel_str = "없음"

                char_text += f"\n  {name}: 감정=({emo_str}), 관계=({rel_str})"
                if s.get("purpose"):
                    char_text += f", 목적={s['purpose']}"
                if s.get("values"):
                    char_text += f", 가치관={s['values']}"
                if s.get("revealed_secrets"):
                    char_text += f", 드러난비밀={s['revealed_secrets']}"

        event_text = ""
        event_progress = world_state.get("event_progress", {})
        event_flags = world_state.get("event_flags", {})
        if events and event_progress:
            event_text = "\n[사건 진행 현황]"
            for e in events:
                eid = e.get("event_id", "")
                progress = event_progress.get(eid, 0)
                completed = event_flags.get(eid, False)
                status = "완료" if completed else f"{progress}/{e.get('progress_max', 3)}"
                event_text += f"\n  [{eid}] {e.get('name')}: {status}"

        consecutive_text = ""
        last_type = consecutive.get("last_type")
        count = consecutive.get("count", 0)
        if last_type and count > 1:
            risk_mod = consecutive.get("risk_modifier", 1.0)
            change_mod = consecutive.get("change_modifier", 1.0)
            consecutive_text = (
                f"\n[연속 선택 보정] {last_type} {count}회 연속 "
                f"→ risk_modifier={risk_mod:.1f}, change_modifier={change_mod:.1f}"
            )

        current_time = world_state.get("current_time", "")
        current_place = world_state.get("current_place", "")
        memory_section = f"\n[기억 요약]\n{memory_summary}\n" if memory_summary else ""

        state_text = f"""
[현재 상태]
- 시간: {current_time} | 위치: {current_place}
- 진행 턴: {turn}
{memory_section}- 최근 이야기:{history_text if history_text else " (게임 시작)"}
{char_text}
{event_text}
{consecutive_text}
"""

        if choice_text:
            action = f"\n[유저 선택]\n{choice_text}"
        else:
            action = "\n[게임 시작 - 첫 장면을 시작해주세요]"

        return state_text + action + "\n\n위 상황에 이어 다음 장면을 JSON으로 생성하세요."

    def build_hint_prompt(
        self,
        choice: dict,
        layer2_state: dict,
        content_context: str,
    ) -> tuple[str, str]:
        """선택지 힌트 생성용 프롬프트 (5코인)"""
        char_states = layer2_state.get("char_states", {})
        parts = []
        for name, s in char_states.items():
            emotion = s.get("emotion", {})
            if isinstance(emotion, dict):
                emo_str = "/".join(f"{k}:{v}" for k, v in emotion.items())
            else:
                emo_str = str(emotion)
            rels = s.get("relationships", {})
            rel_parts = []
            if isinstance(rels, dict) and rels:
                for k, v in rels.items():
                    if isinstance(v, dict):
                        rel_parts.append(f"{k}(호의:{v.get('호의', 50)}/악의:{v.get('악의', 0)})")
                    else:
                        rel_parts.append(f"{k}:{v:+d}")
            rel_str = "/".join(rel_parts)
            parts.append(f"{name}(감정:{emo_str}" + (f", 관계:{rel_str}" if rel_str else "") + ")")
        char_summary = ", ".join(parts)

        system = f"""당신은 비주얼 노벨 게임의 힌트 제공자입니다.
주어진 선택지를 선택했을 때의 결과를 간접적·암시적으로 한 문장만 제공하세요.
직접적인 결과나 수치를 언급하지 마세요. 시적으로 짧게 암시하세요.

세계관: {content_context[:300]}
현재 등장인물 상태: {char_summary}

반드시 JSON으로 응답: {{"hint": "암시 한 문장"}}
"""
        return system, f'선택지: "{choice.get("text", "")}"'

    def build_chat_prompt(
        self,
        character: dict,
        context: str,
        message: str,
        layer2_state: dict,
    ) -> tuple[str, str]:
        """1:1 캐릭터 체팅용 프롬프트"""
        static = character.get("static") or character.get("external", {})
        behavioral = character.get("behavioral") or {}
        dynamic = character.get("dynamic") or character.get("internal", {})
        forbidden = static.get("forbidden") or dynamic.get("forbidden", "")
        forbidden_line = f"- 절대금지: {forbidden}" if forbidden else ""
        values = behavioral.get("values") or dynamic.get("values", "")
        appearance = static.get("appearance") or dynamic.get("appearance", "")
        joy = dynamic.get("joy", 50)
        anger = dynamic.get("anger", 0)
        mood_str = dynamic.get("mood") or f"희={joy}/노={anger}"

        system = f"""당신은 {static.get('name')}입니다.
성격과 말투를 유지하며 유저와 대화하세요.

[캐릭터 설정]
- 성격: {static.get('personality', '')}
- 말투: {static.get('speech_style', '')}
- 가치관: {values}
- 외모: {appearance}
- 기분: {mood_str}
{forbidden_line}

[세계관]
{context[:500]}

반드시 JSON으로 응답: {{"reply": "대사", "mood": "감정상태"}}
"""
        return system, message

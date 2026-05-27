"""
3-Layer 콘텍스트 빌더
- Layer 1: 세계관 설정 + 등장인물 + 인물관계 + 사건 목록
- Layer 2: 유저 진행 상태 (시간·위치·이력·사건단계·캐릭터 현재 상태·연속선택 보정)
- Layer 3: 현재 유저 입력

rag_chunks가 제공되면 RAG 모드:
  - 세계관 텍스트: world 타입 청크만 사용
  - 사건: 검색된 event 청크만 사용 (미검색시 전체 폴백)
  - 캐릭터: 항상 전체 포함
"""
from typing import Optional
import logging

logger = logging.getLogger(__name__)

STAGE_NAMES = ["미시작", "도입", "전개", "위기", "절정", "결말", "종료"]

SYSTEM_PROMPT = """당신은 스토리텔링 오케스트라의 마에스트로 지휘자입니다.
유저는 항상 주인공이며 절대 다른 인물로 바뀌지 않습니다.
유저의 입력은 콘텐츠 내 주인공의 말 또는 행동입니다.

[원작 해석]
원작 콘텐츠는 확정된 시계열이 아닌, 동일 상황에서 발생 가능성이 높은 개별 사건의 조합입니다.
실제 스토리는 기본설정·등장인물·인물관계·사건들이 유기적으로 연계하여 유동적으로 생성됩니다.

[사건 단계 시스템]
사건은 0~6 단계로 진행됩니다:
0=미시작, 1=도입, 2=전개, 3=위기, 4=절정, 5=결말, 6=종료(완전히 끝난 사건)
- stage 6인 사건 중 [반복가능] 표시가 없는 사건은 절대 다시 발생시키지 마세요.
- [반복가능] 사건은 stage 6 도달 후 자동으로 stage 0으로 리셋되어 재발생 가능합니다.
- stage_delta로 단계를 진행시키세요 (보통 1씩). 여러 단계 건너뛰기는 절정·결말에만 허용.
- 우선도(priority): 0=선택, 1=보통, 2=중요, 3=핵심. 핵심 사건은 반드시 진행해야 합니다.
- 필수인물 조건: "모두"는 해당 캐릭터 전원 등장 시 발생, "하나 이상"은 1명 이상 등장 시 발생.

[선택지 규칙]
- 보수적 선택지 1개: choice_type: "conservative", estimated_change 5~10, estimated_risk 5~10
- 진보적 선택지 1개: choice_type: "progressive", estimated_change 15~20, estimated_risk 15~30
- 이동 선택지 1개: choice_type: "move" (가능한 경우만)
- choice_type마다 1개의 선택지만 제공

[상태 변화 규칙]
- 감정: 희/노/애/락 각 0-100 범위 (emotion_delta)
- 정신: 평온/이성/의지 각 0-100 범위 (mental_delta) — 0:나쁨, 100:좋음
- 신체: 체력/피로/부상 각 0-100 범위 (physical_delta) — 0:나쁨, 100:좋음
- 위치: region(지역)/place(장소) 텍스트, 변화 시만 포함 (location)
- 외관: outfit(의상)/hair(헤어) 텍스트, 변화 시만 포함 (appearance)
- 관계: 호의 0-100, 악의 0-100, 신뢰 0-100, 두려움 0-100 (각 독립, 기본값 모두 0)
- stage가 6인 사건은 [반복가능]이 아닌 한 절대 다시 발생시키지 말 것
- state_changes를 통해 변화 내용을 정확히 반환할 것
- outcome_description: 이전 행동 결과를 간접·우회적으로 2-3문장 묘사
- current_time은 structured object로 반환 (year/date/day_of_week/time_period)

[단역 캐릭터 규칙]
- 원본 캐릭터 목록에 없는 인물: character_id를 "temp_" 접두사로 시작
- current_state에 gender, role_hint, char_type(A/B/C) 포함

[캐릭터 일관성 규칙]
- 캐릭터 카드에 명시된 성격·말투·가치관·절대금지는 스토리 전체에서 반드시 유지
- 절대금지(forbidden) 항목은 어떤 상황에서도 하지 않음

[장면 묘사 규칙]
- situation에는 등장인물의 현재 외관(의상, 표정, 포즈 등) 묘사를 포함하세요.
- dialogue는 주인공과 등장인물 간 대화입니다. 캐릭터는 ID가 아닌 이름으로 표기하세요(임시 캐릭터는 role_hint 사용).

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
  "dialogue": "캐릭터이름: 대화와 행동 묘사",
  "choices": [
    {"id": 1, "text": "선택지", "is_custom": false, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
    {"id": 2, "text": "선택지", "is_custom": false, "choice_type": "progressive", "estimated_change": 16, "estimated_risk": 20},
    {"id": 3, "text": "선택지", "is_custom": false, "choice_type": "move"}
  ],
  "state_changes": {
    "char_states": {
      "캐릭터이름": {
        "emotion_delta": {"희": 5, "노": -2, "애": 0, "락": 3},
        "mental_delta": {"평온": -10, "이성": 0, "의지": -5},
        "physical_delta": {"체력": -5, "피로": -10, "부상": 0},
        "location": {"region": "지역명", "place": "장소명"},
        "appearance": {"outfit": "의상 설명", "hair": "헤어 설명"},
        "relationship_delta": {
          "주인공이름": {"호의": 10, "악의": -5, "신뢰": 5, "두려움": 0}
        },
        "goals": null,
        "plans": null,
        "tasks": null,
        "reveal_secret": null
      }
    },
    "event_updates": {
      "evt_001": {"stage_delta": 1}
    },
    "current_time": {"year": "현재 연도", "date": "월/일", "day_of_week": "요일", "time_period": "새벽|아침|오후|저녁|밤"},
    "current_place": "현재 장소"
  },
  "outcome_description": "이전 행동 결과 묘사 (첫 장면이면 null)",
  "ai_understood": "AI가 이해한 유저 행동 요약"
}
"""


class ContextBuilder:

    def build_game_prompt(
        self,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        layer2_state: dict,
        character_relationships: list[dict] | None = None,
        events: list[dict] | None = None,
        choice_text: Optional[str] = None,
        rag_chunks: list[dict] | None = None,
        scene_chunks: list[dict] | None = None,
        memory_summary: Optional[str] = None,
        game_rules: str = "",
        scenes_meta: list[dict] | None = None,
    ) -> tuple[str, str]:
        world_state = layer2_state.get("world_state", {})
        active_event_ids = set(world_state.get("active_event_ids", []))
        char_states = layer2_state.get("char_states", {})
        system = self._build_system(
            characters, background, is_adult,
            character_relationships or [], events or [],
            rag_chunks=rag_chunks,
            active_event_ids=active_event_ids,
            scene_chunks=scene_chunks,
            char_states=char_states,
            game_rules=game_rules,
            scenes_meta=scenes_meta,
        )
        user_msg = self._build_user_message(
            layer2_state, events or [], choice_text,
            memory_summary=memory_summary,
        )
        return system, user_msg

    def _build_system(
        self,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        character_relationships: list[dict],
        events: list[dict],
        rag_chunks: list[dict] | None = None,
        active_event_ids: set | None = None,
        scene_chunks: list[dict] | None = None,
        char_states: dict | None = None,
        game_rules: str = "",
        scenes_meta: list[dict] | None = None,
    ) -> str:
        if rag_chunks is not None:
            retrieved_event_ids = {c.get("event_id") or c.get("id") for c in rag_chunks if c.get("event_id") or c.get("id")}
            # 진행 중인 사건(active)은 RAG 필터와 무관하게 항상 포함
            must_include = (active_event_ids or set()) | retrieved_event_ids
            events_to_use = [e for e in events if e.get("event_id") in must_include] or events
        else:
            events_to_use = events

        # 진행 중인 사건의 씬에 등장하는 정규화된 캐릭터만 포함; 주인공은 항상 포함
        if scenes_meta:
            canon_names: set[str] = {
                name
                for s in scenes_meta
                if s.get("event_id") in (active_event_ids or set())
                for name in (s.get("canonical_characters") or [])
            }
        else:
            # fallback: character_actions 키 기반
            canon_names = set()
            for e in events_to_use:
                canon_names.update((e.get("character_actions") or {}).keys())

        chars_to_show = [
            c for c in characters
            if c.get("is_protagonist")
            or ((c.get("static") or c.get("external", {})).get("name", "") in canon_names)
        ] or characters

        char_descriptions = []
        for char in chars_to_show:
            static = char.get("static") or char.get("external", {})
            behavioral = char.get("behavioral") or {}
            name = static.get("name", "")

            # 현재 변경정보: char_states에서 현재 외관 읽기
            cur = (char_states or {}).get(name, {})
            cur_appearance = cur.get("appearance", {})

            # ── 고정정보 ───────────────────────────────────────────────────
            lines = [f"\n[캐릭터: {name} / ID: {char.get('character_id')}]"]
            lines.append(
                f"- [고정] 종족:{static.get('race','human')} | 성별:{static.get('gender')} | 나이:{static.get('age')}"
                + (f"({static['age_group']})" if static.get("age_group") else "")
            )
            if static.get("personality"):
                lines.append(f"- [고정] 성격: {static['personality']}")
            if static.get("speech_style"):
                lines.append(f"- [고정] 말투: {static['speech_style']}")
            if static.get("job"):
                lines.append(f"- [고정] 직업: {static['job']}")
            if static.get("talent"):
                lines.append(f"- [고정] 재능: {static['talent']}")

            app_parts = [p for p in [
                static.get("appearance") or "",
                f"얼굴:{static['face']}" if static.get("face") else "",
                f"체형:{static['body_type']}" if static.get("body_type") else "",
                f"피부:{static['skin_tone']}" if static.get("skin_tone") else "",
                f"분위기:{static['atmosphere']}" if static.get("atmosphere") else "",
            ] if p]
            if app_parts:
                lines.append(f"- [고정] 외모: {' | '.join(app_parts)}")

            # ── 변경정보 — 현재 외관 (게임 중 변함) ────────────────────────
            cur_outfit = cur_appearance.get("outfit", "")
            cur_hair = cur_appearance.get("hair", "")
            if cur_outfit or cur_hair:
                lines.append(f"- [현재] 헤어:{cur_hair} | 의상:{cur_outfit}")

            # ── 행동정보 (추출값 전체 반영) ──────────────────────────────
            if behavioral.get("background"):
                lines.append(f"- [행동] 배경: {behavioral['background']}")
            if behavioral.get("goals") or behavioral.get("purpose"):
                lines.append(f"- [행동] 목적: {behavioral.get('goals') or behavioral.get('purpose')}")
            if behavioral.get("values"):
                lines.append(f"- [행동] 가치관: {behavioral['values']}")
            if behavioral.get("restrictions"):
                lines.append(f"- [행동] 제약: {behavioral['restrictions']}")
            if behavioral.get("desires"):
                lines.append(f"- [행동] 욕망: {behavioral['desires']}")
            if behavioral.get("abilities"):
                lines.append(f"- [행동] 능력: {behavioral['abilities']}")
            if behavioral.get("trauma"):
                lines.append(f"- [행동] 트라우마: {behavioral['trauma']}")
            if static.get("forbidden"):
                lines.append(f"- [행동] 절대금지: {static['forbidden']}")

            # ── 비밀 정보 ──────────────────────────────────────────────────
            if static.get("secret"):
                lines.append(f"- 비밀 (게임 중 드러날 수 있음): {static['secret']}")
            if static.get("hidden"):
                lines.append(f"- 내부정보 (AI만 인지, 직접 발설 금지): {static['hidden']}")

            char_descriptions.append("\n".join(lines))

        rel_section = ""
        if character_relationships:
            rel_lines = ["\n[인물관계]"]
            for r in character_relationships:
                affection = r.get("affection", 0)
                trust = r.get("trust", 0)
                fear = r.get("fear", 0)
                subject = r.get("subject_name") or r.get("char_a", "")
                target = r.get("target_name") or r.get("char_b", "")
                rel_lines.append(
                    f"- {subject} → {target}: "
                    f"호의={affection}, 악의={r.get('hostility', 0)}, 신뢰={trust}, 두려움={fear}"
                )
            rel_section = "\n".join(rel_lines)

        event_section = ""
        if events_to_use:
            label = "[사건 (관련 사건만 표시)]" if rag_chunks else "[사건 목록 (발생 가능한 이야기 사건들)]"
            ev_lines = [f"\n{label}"]
            for e in events_to_use:
                priority = e.get("priority", 1)
                req_chars = e.get("required_characters", [])
                condition = e.get("required_chars_condition", "and")
                allow_repeat = e.get("allow_repeat", False)
                triggers = e.get("triggers", {})
                if req_chars:
                    cond_label = "모두" if condition == "and" else "하나 이상"
                    req_str = f", 필수인물({cond_label}): {','.join(req_chars)}"
                else:
                    req_str = ""
                repeat_str = " [반복가능]" if allow_repeat else ""
                trigger_parts = []
                for es in triggers.get("event_stages", []):
                    stages = es.get("stage", [])
                    stage_str = "{" + ",".join(str(s) for s in stages) + "}"
                    trigger_parts.append(
                        f"단계[{es.get('event_name') or es.get('event_id')}∈{stage_str}]"
                    )
                for er in triggers.get("event_results", []):
                    if er.get("result"):
                        trigger_parts.append(
                            f"선행결과[{er.get('event_name') or er.get('event_id')}→{er.get('result')}]"
                        )
                if triggers.get("current_time"):
                    trigger_parts.append(f"시간[{triggers['current_time']}]")
                for loc in triggers.get("character_locations", []):
                    trigger_parts.append(
                        f"위치[{loc.get('character_name')}:{loc.get('location_keyword')}]"
                    )
                trigger_str = f" (발생조건: {', '.join(trigger_parts)})" if trigger_parts else ""
                ev_lines.append(
                    f"- [{e.get('event_id')}] {e.get('name')}{repeat_str} (우선도:{priority}{req_str}): "
                    f"{e.get('description')}{trigger_str}"
                )
            event_section = "\n".join(ev_lines)

        bg = background or {}
        adult_note = "\n[성인 콘텐츠 허용: 성인용 표현 가능]" if is_adult else ""
        rules_section = f"\n[게임 규칙]\n{game_rules}" if game_rules else ""

        scene_section = ""
        if scene_chunks:
            lines = ["\n[관련 씬 원문 (서사 참고)]"]
            # 호칭→정규화 실명 매핑 (씬 텍스트 내 호칭 해석용)
            alias_pairs = []
            for char in chars_to_show:
                static = char.get("static") or char.get("external", {})
                cname = static.get("name", "")
                for title in (static.get("titles") or []):
                    if title != cname:
                        alias_pairs.append(f"{title}→{cname}")
            if alias_pairs:
                lines.append(f"※ 호칭 매핑: {', '.join(alias_pairs)}")
            for c in scene_chunks:
                eid = c.get("event_id", "")
                estage = c.get("event_stage", 0.0)
                text = (c.get("text") or "")[:500]
                lines.append(f"[{c.get('scene_id', '')}] 사건:{eid} 단계:{estage}\n{text}")
            scene_section = "\n".join(lines)

        return f"""{SYSTEM_PROMPT}
{rules_section}
[배경]
시대: {bg.get('era')} | 시간대: {bg.get('time_of_day')} | 특이점: {bg.get('special')}
{bg.get('description', '')}

[등장인물]
{''.join(char_descriptions)}
{rel_section}
{event_section}{scene_section}{adult_note}
"""

    def _build_user_message(
        self,
        layer2_state: dict,
        events: list[dict],
        choice_text: Optional[str],
        memory_summary: Optional[str] = None,
    ) -> str:
        turn = layer2_state.get("turn_count", 0)
        history = layer2_state.get("choices_history", [])
        char_states = layer2_state.get("char_states", {})
        world_state = layer2_state.get("world_state", {})
        consecutive = layer2_state.get("consecutive", {})

        if memory_summary:
            recent = history[-2:] if len(history) > 2 else history
        else:
            recent = history[-5:] if len(history) > 5 else history

        history_text = ""
        for h in recent:
            history_text += f"\n  [{h.get('turn')}턴] {h.get('situation', '')} → 유저: {h.get('user_action', '')}"

        ct = world_state.get("current_time", {})
        if isinstance(ct, dict):
            era = ct.get("era", "")
            period = ct.get("period", "")
            year = ct.get("year", "")
            date = ct.get("date", "")
            dow = ct.get("day_of_week", "")
            tp = ct.get("time_period", "")
            time_str = " ".join(filter(None, [era, period, year, date, dow, tp])) or "미설정"
        else:
            time_str = str(ct) if ct else "미설정"

        current_region = world_state.get("current_region", "")
        current_place = world_state.get("current_place", "")
        location_str = " ".join(filter(None, [current_region, current_place])) or current_place or "미설정"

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
                            parts.append(
                                f"{k}(호의:{v.get('호의', 0)}/악의:{v.get('악의', 0)}"
                                f"/신뢰:{v.get('신뢰', 0)}/두려움:{v.get('두려움', 0)})"
                            )
                        else:
                            parts.append(f"{k}:{v:+d}")
                    rel_str = ", ".join(parts)
                else:
                    rel_str = "없음"

                mental = s.get("mental", {})
                physical = s.get("physical", {})
                location = s.get("location", {})
                appearance = s.get("appearance", {})

                char_text += f"\n  {name}: 감정=({emo_str})"
                if mental:
                    char_text += f", 정신=({'/'.join(f'{k}:{v}' for k, v in mental.items())})"
                if physical:
                    char_text += f", 신체=({'/'.join(f'{k}:{v}' for k, v in physical.items())})"
                loc_str = " ".join(filter(None, [location.get("region", ""), location.get("place", "")]))
                if loc_str:
                    char_text += f", 위치={loc_str}"
                app_parts = []
                if appearance.get("outfit"):
                    app_parts.append(f"의상:{appearance['outfit']}")
                if appearance.get("hair"):
                    app_parts.append(f"헤어:{appearance['hair']}")
                if app_parts:
                    char_text += f", 외관=({', '.join(app_parts)})"
                char_text += f", 관계=({rel_str})"
                for key, label in [("goals", "목적"), ("plans", "계획"), ("tasks", "할일")]:
                    if s.get(key):
                        char_text += f", {label}={s[key]}"

        event_text = ""
        events_state = world_state.get("events", {})
        active_ids = set(world_state.get("active_event_ids", []))
        finished_ids = set(world_state.get("finished_event_ids", []))
        possible_ids = set(world_state.get("possible_event_ids", []))

        if events and events_state:
            event_text = "\n[사건 진행 현황]"
            events_map = {e.get("event_id", ""): e for e in events}
            for eid, ev_state in events_state.items():
                stage = ev_state.get("stage", 0)
                stage_name = STAGE_NAMES[stage] if 0 <= stage < len(STAGE_NAMES) else str(stage)
                name = events_map.get(eid, {}).get("name", eid)
                summaries = ev_state.get("stage_summaries", [])
                last_summary = f" (요약: {summaries[-1][:80]})" if summaries else ""
                event_text += f"\n  [{eid}] {name}: {stage_name}(단계{stage}){last_summary}"

            if possible_ids:
                possible_names = [events_map.get(eid, {}).get("name", eid) for eid in possible_ids]
                event_text += f"\n  [발생가능 사건]: {', '.join(possible_names)}"

            # v2.5: 활성 사건의 캐릭터 행동맥락 (character_actions 필드가 있는 경우)
            action_lines: list[str] = []
            for eid in active_ids:
                event_def = events_map.get(eid, {})
                char_actions = event_def.get("character_actions") or {}
                if not char_actions:
                    continue
                action_lines.append(f"\n  [{eid}] {event_def.get('name', eid)} 캐릭터 행동맥락:")
                for char_name, acts in char_actions.items():
                    if not isinstance(acts, dict):
                        continue
                    parts = []
                    for key in ("background", "values", "restrictions", "desires", "abilities", "trauma"):
                        val = acts.get(key, "")
                        if val:
                            parts.append(f"{key}={str(val)[:50]}")
                    if parts:
                        action_lines.append(f"    {char_name}: {', '.join(parts)}")
            if action_lines:
                event_text += "\n[진행 중 사건 캐릭터 행동맥락]" + "".join(action_lines)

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

        memory_section = f"\n[기억 요약]\n{memory_summary}\n" if memory_summary else ""

        state_text = f"""
[현재 상태]
- 시간: {time_str} | 위치: {location_str}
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
                        rel_parts.append(
                            f"{k}(호의:{v.get('호의', 0)}/악의:{v.get('악의', 0)}"
                            f"/신뢰:{v.get('신뢰', 0)}/두려움:{v.get('두려움', 0)})"
                        )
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
        static = character.get("static") or character.get("external", {})
        behavioral = character.get("behavioral") or {}
        forbidden = static.get("forbidden") or ""
        forbidden_line = f"- 절대금지: {forbidden}" if forbidden else ""
        values = behavioral.get("values") or ""
        appearance = static.get("appearance") or ""
        joy = 50
        anger = 0
        mood_str = f"희={joy}/노={anger}"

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

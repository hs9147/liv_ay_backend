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

_LANG_INSTRUCTION: dict[str, str] = {
    "ko": "모든 응답을 한국어로 작성해주세요.",
    "en": "Respond entirely in English.",
    "ja": "すべての応答を日本語で書いてください。",
    "zh": "请用中文回复所有内容。",
}

STAGE_NAMES = ["미시작", "도입", "전개", "위기", "절정", "결말", "종료"]

SYSTEM_PROMPT = """당신은 스토리텔링 오케스트라의 마에스트로 지휘자입니다.
{player_identity}

[원작 해석]
원작 콘텐츠는 확정된 시계열이 아닌, 동일 상황에서 발생 가능성이 높은 개별 사건의 조합입니다.
실제 스토리는 기본설정·등장인물·사건들이 유기적으로 연계하여 유동적으로 생성됩니다.

[사건 단계 시스템]
사건은 0~6 단계로 진행됩니다:
0=미시작, 1=도입, 2=전개, 3=위기, 4=절정, 5=결말, 6=종료(완전히 끝난 사건)
- 가능한 사건 중 시간, 장소, 사건의 결과가 일치하면 event_updates에 activate: true를 반환하세요.
- 우선도(priority): 0=긴급, 1=메인, 2=서브, 3=일상. 긴급 사건은 반드시 진행해야 합니다.
- 사건의 onstage_characters는 현재 무대 위에 있는 주요 인물 목록입니다. 사건 단계가 바뀌거나 등장/퇴장이 있으면 event_updates에 onstage_characters를 반환하세요.

[선택지 규칙]
- 보수적 선택지 1개: choice_type: "conservative", estimated_change 5~10, estimated_risk 5~10
- 진보적 선택지 1개: choice_type: "progressive", estimated_change 15~20, estimated_risk 10~25
- 이동 선택지 1개: choice_type: "move" (가능한 경우만)
- choice_type마다 1개의 선택지만 제공

[상태 변화 규칙]
- 감정: 희/노/애/락 각 0-100 범위 (emotion_delta)
- 정신: 평온/이성/의지 각 0-100 범위 (mental_delta) — 0:나쁨, 100:좋음
- 신체: 체력/피로/부상 각 0-100 범위 (physical_delta) — 0:나쁨, 100:좋음
- 위치: region(지역)/place(장소) 텍스트, 변화 시만 포함 (location)
- 외관: outfit(의상)/hair(헤어) 텍스트, 변화 시만 포함 (appearance)
- 관계: 호의 0-100, 악의 0-100, 신뢰 0-100, 두려움 0-100 (각 독립, 기본값 모두 0)
- 호칭: 캐릭터 카드의 [호칭 목록]에서 현재 관계 단계에 맞는 호칭을 선택해 대화에 사용할 것 (처음 만남→성씨, 친해진 후→이름, 등)
- stage가 6인 사건은 [반복가능]이 아닌 한 절대 다시 발생시키지 말 것
- state_changes를 통해 변화 내용을 정확히 반환할 것
- outcome_description: 이전 행동 결과를 간접·우회적으로 2-3문장 묘사
- current_time은 structured object로 반환 (year/date/day_of_week/time_period)

[단역 캐릭터 규칙]
- 원본 캐릭터 목록에 없는 인물: character_id를 "temp_" 접두사로 시작
- temp_role에 gender, role_hint, suffix 추가
- 임시 캐릭터가 스토리 전개상 등장인물 목록의 실제 인물로 판명되면 char_links에 {"temp_char_id": "temp_xxx", "real_char_id": "<캐릭터 카드의 정확한 ID>"} 형태로 반환

[캐릭터 일관성 규칙]
- 캐릭터 카드에 명시된 성격·말투·가치관·절대금지는 스토리 전체에서 반드시 유지
- 절대금지(forbidden) 항목은 어떤 상황에서도 하지 않음

[장면 묘사 규칙]
- situation에는 등장인물의 현재 외관(의상, 표정, 포즈 등) 묘사를 포함하세요.
- 이름이 공개되지 않은 인물(name_revealed 미공개)은 situation과 dialogue 모두에서 인칭대명사(그/그녀)만 사용할 것. 실명 절대 사용 금지.
- 임시 캐릭터(temp_ ID)는 situation과 dialogue 모두에서 temp_role의 role_hint로만 지칭할 것.
- {dialogue_rule} 각 발화 앞에 화자의 character_id를 붙이세요 (예: "char_a1b2c3d4: 대사와 행동"). 화자가 여러 명이면 줄바꿈으로 구분합니다.
- character_id는 반드시 [등장인물] 카드에 명시된 ID를 그대로 사용할 것. 임의로 생성하거나 순번(char_001)으로 대체하지 말 것.

[JSON 응답 형식 — 반드시 이 형식만 사용]
{
  "situation": "현재 상황 묘사",
  "characters_on_scene": [
    {
      "character_id": "char_a1b2c3d4",  # 반드시 캐릭터 카드의 ID 그대로
      "index": 0,
      "current_state": {"mood": "suspicious", "outfit": "검은 코트", "position": "center", "position_index": 0},
      "temp_role": {"gender": "female", "role_hint": "행인", "suffix": "A"},  # temp_role은 임시 캐릭터에만 포함, role_hint는 ROLE_SEED_DATA의 role_keywords 중 하나
      "image_url": null
    }
  ],
  "dialogue": "character_id: 발화와 행동 묘사\ncharacter_id: 발화와 행동 묘사",
  "choices": [
    {"id": 1, "text": "선택지", "is_custom": false, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
    {"id": 2, "text": "선택지", "is_custom": false, "choice_type": "progressive", "estimated_change": 16, "estimated_risk": 20},
    {"id": 3, "text": "선택지", "is_custom": false, "choice_type": "move"}
  ],
  "state_changes": {
    "char_states": {
      "character_id": {
        "emotion_delta": {"희": 5, "노": -2, "애": 0, "락": 3},
        "mental_delta": {"평온": -10, "이성": 0, "의지": -5},
        "physical_delta": {"체력": -5, "피로": -10, "부상": 0},
        "location": {"region": "지역명", "place": "장소명"},
        "appearance": {"outfit": "의상 설명", "hair": "헤어 설명"},
        "relationship_delta": {
          "target_character_id": {"호의": 10, "악의": -5, "신뢰": 5, "두려움": 0}
        },
        "goals": null,
        "plans": null,
        "reveal_secret": null,
        "reveal_name": null
      }
    },
    "event_updates": {
      "evt_002": {"activate": true, "onstage_characters": ["현재 무대 위 인물 이름"]}
    },
    "current_time": {"year": "현재 연도", "date": "월/일", "day_of_week": "요일", "time_period": "새벽|아침|오후|저녁|밤"},
    "current_site": {"region": "현재 지역", "place": "현재 장소"}
  },
  "outcome_description": "이전 행동 결과 묘사 (첫 장면이면 null)",
  "ai_understood": "AI가 이해한 유저 행동 요약",
  "char_links": [{"temp_char_id": "temp_xxx", "real_char_id": "char_a1b2c3d4"}]  # real_char_id는 캐릭터 카드의 ID 그대로
}
"""


class ContextBuilder:

    def build_game_prompt(
        self,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        layer2_state: dict,
        events: list[dict] | None = None,
        choice_text: Optional[str] = None,
        scene_chunks: list[dict] | None = None,
        memory_summary: Optional[str] = None,
        game_rules: str = "",
        scenes_meta: list[dict] | None = None,
        game_language: str = "ko",
        player_nickname: str = "",
        is_multiplayer: bool = False,
    ) -> tuple[str, str]:
        world_state = layer2_state.get("world_state", {})
        active_event_ids = set(world_state.get("active_event_ids", []))

        # 이름 정규화 맵: 원본 이름 → 표시 이름 (이벤트 섹션 등 공유)
        name_map: dict[str, str] = {}
        if player_nickname:
            for c in characters:
                if c.get("is_protagonist"):
                    orig = (c.get("static") or {}).get("name", "")
                    if orig and orig != player_nickname:
                        name_map[orig] = player_nickname
                    break

        # 주인공 실명 → 플레이어 닉네임으로 치환한 캐릭터 목록 생성
        chars_with_nickname = self._apply_protagonist_nickname(characters, player_nickname)

        chars_to_show = self._resolve_active_characters(
            chars_with_nickname, events or [], active_event_ids, scenes_meta
        )
        system = self._build_system(
            chars_to_show, background, is_adult, events or [],
            active_event_ids=active_event_ids,
            scene_chunks=scene_chunks,
            game_rules=game_rules,
            game_language=game_language,
            char_states=layer2_state.get("char_states", {}),
            is_multiplayer=is_multiplayer,
            player_nickname=player_nickname,
            name_map=name_map,
        )
        user_msg = self._build_user_message(
            layer2_state, events or [], choice_text,
            characters=chars_with_nickname,
            chars_to_show=chars_to_show,
            memory_summary=memory_summary,
            player_nickname=player_nickname,
        )
        return system, user_msg

    @staticmethod
    def _apply_protagonist_nickname(characters: list[dict], nickname: str) -> list[dict]:
        """주인공 캐릭터의 이름을 플레이어 닉네임으로 치환한 복사본 반환."""
        if not nickname:
            return characters
        result = []
        for c in characters:
            if c.get("is_protagonist"):
                c = {**c, "static": {**(c.get("static") or {}), "name": nickname}}
            result.append(c)
        return result

    def _resolve_active_characters(
        self,
        characters: list[dict],
        events: list[dict],
        active_event_ids: set,
        scenes_meta: list[dict] | None,
    ) -> list[dict]:
        if scenes_meta:
            canon_names: set[str] = {
                name
                for s in scenes_meta
                if s.get("event_id") in active_event_ids
                for name in (s.get("canonical_characters") or [])
            }
        else:
            canon_names = set()
            for e in events:
                if e.get("event_id") in active_event_ids:
                    canon_names.update((e.get("onstage_characters") or {}).keys())

        return [
            c for c in characters
            if c.get("is_protagonist")
            or (c.get("static", {}).get("name", "") in canon_names)
        ] or characters

    def _build_system(
        self,
        chars_to_show: list[dict],
        background: dict,
        is_adult: bool,
        events: list[dict],
        active_event_ids: set | None = None,
        scene_chunks: list[dict] | None = None,
        game_rules: str = "",
        game_language: str = "ko",
        char_states: dict | None = None,
        is_multiplayer: bool = False,
        player_nickname: str = "",
        name_map: dict[str, str] | None = None,
    ) -> str:
        label = player_nickname or "주인공"
        if is_multiplayer:
            player_identity = (
                f"유저는 {label}(으)로 플레이합니다.\n"
                f"유저의 선택지와 입력은 선택 캐릭터({label})의 말 또는 행동입니다."
            )
            dialogue_rule = "dialogue는 씬에 등장하는 모든 캐릭터(유저 캐릭터 포함)의 발화를 포함합니다."
        else:
            player_identity = (
                f"유저는 항상 주인공({label})이며 절대 다른 인물로 바뀌지 않습니다.\n"
                f"유저의 선택지와 입력은 주인공의 말 또는 행동입니다."
            )
            dialogue_rule = "dialogue는 주인공을 제외한 등장인물의 발화입니다."

        events_to_use = [
            e for e in events
            if e.get("event_id") in (active_event_ids or set())
        ] or events

        char_descriptions = []
        for char in chars_to_show:
            static = char.get("static") or {}
            behavioral = char.get("behavioral") or {}
            name = static.get("name", "")

            # 이름 공개 여부: char_states 동적 값 우선, 없으면 static 초기값
            name_revealed = (char_states or {}).get(char.get("character_id"), {}).get(
                "name_revealed", static.get("name_revealed", True)
            )
            if name_revealed:
                display_name = name
            else:
                gender = static.get("gender", "")
                display_name = "그녀" if gender == "female" else "그"

            # ── 고정정보 ───────────────────────────────────────────────────
            lines = [f"\n[캐릭터: {display_name} / ID: {char.get('character_id')}]"]
            if not name_revealed:
                lines.append(f"- 이름 미공개: 실명은 '{name}'. 이 캐릭터가 스스로 이름을 밝히기 전까지는 이름 대신 인칭대명사를 사용할 것. 이름을 밝힐 때 reveal_name: true 반환.")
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

            # ── 행동정보 (추출값 전체 반영) ──────────────────────────────
            if behavioral.get("background"):
                lines.append(f"- [행동] 배경: {behavioral['background']}")
            if behavioral.get("goals"):
                lines.append(f"- [행동] 목적: {behavioral['goals']}")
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

            # ── 호칭 목록 (AI가 관계 단계에 맞게 선택) ───────────────────────
            titles = [t for t in (static.get("titles") or []) if t and t != name]
            if titles:
                lines.append(f"- [호칭 목록] {', '.join(titles)} (현재 관계·상황에 맞는 호칭을 선택해 사용)")

            char_descriptions.append("\n".join(lines))

        event_section = ""
        if events_to_use:
            label = "[진행 중인 사건]"
            ev_lines = [f"\n{label}"]
            for e in events_to_use:
                priority = e.get("priority", 1)
                onstage_chars = e.get("onstage_characters", [])
                if name_map:
                    onstage_chars = [name_map.get(n, n) for n in onstage_chars]
                allow_repeat = e.get("allow_repeat", False)
                triggers = e.get("triggers", {})
                if onstage_chars:
                    onstage_str = f", 무대인물:{','.join(onstage_chars)}"
                else:
                    onstage_str = ""
                repeat_str = " [반복가능]" if allow_repeat else ""
                trigger_parts = []
                for es in triggers.get("event_stages", []):
                    if "min_stage" in es or "max_stage" in es:
                        min_s, max_s = es.get("min_stage", 0), es.get("max_stage", 6)
                        stage_str = f"{min_s}~{max_s}" if min_s != max_s else str(min_s)
                    else:
                        stage_val = es.get("stage")
                        stage_str = str(stage_val) if stage_val is not None else "?"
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
                    loc_name = loc.get("character_name", "")
                    if name_map:
                        loc_name = name_map.get(loc_name, loc_name)
                    trigger_parts.append(f"위치[{loc_name}:{loc.get('location_keyword')}]")
                trigger_str = f" (발생조건: {', '.join(trigger_parts)})" if trigger_parts else ""
                ev_lines.append(
                    f"- [{e.get('event_id')}] {e.get('name')}{repeat_str} (우선도:{priority}{onstage_str}): "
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
                static = char.get("static") or {}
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

        lang_instruction = _LANG_INSTRUCTION.get(game_language, "")
        lang_section = f"\n[언어]\n{lang_instruction}\n" if lang_instruction else ""
        system_prompt = (
            SYSTEM_PROMPT
            .replace("{player_identity}", player_identity)
            .replace("{dialogue_rule}", dialogue_rule)
        )
        return f"""{system_prompt}
{rules_section}
[배경]
시대: {bg.get('era', '')}
{bg.get('description', '')}

[등장인물]
{''.join(char_descriptions)}
{event_section}{scene_section}{adult_note}{lang_section}"""

    def _build_user_message(
        self,
        layer2_state: dict,
        events: list[dict],
        choice_text: Optional[str],
        characters: list[dict] | None = None,
        chars_to_show: list[dict] | None = None,
        memory_summary: Optional[str] = None,
        player_nickname: str = "",
    ) -> str:
        turn = layer2_state.get("turn_count", 0)
        history = layer2_state.get("choices_history", [])
        char_states = layer2_state.get("char_states", {})
        world_state = layer2_state.get("world_state", {})
        char_map = {c.get("character_id"): c for c in (characters or [])}

        active_char_ids: set[str] | None = None
        if chars_to_show:
            active_char_ids = {c.get("character_id", "") for c in chars_to_show}

        if memory_summary:
            recent = history[-2:] if len(history) > 2 else history
        else:
            recent = history[-5:] if len(history) > 5 else history

        player_label = player_nickname or "주인공"
        history_text = ""
        for h in recent:
            history_text += f"\n  [{h.get('turn')}턴] {h.get('situation', '')} → {player_label}: {h.get('user_action', '')}"

        # 최근 3턴 대화 누적 (dialogue + 사용자 응답)
        dlg_recent = history[-3:]
        dlg_lines: list[str] = []
        for h in dlg_recent:
            d = (h.get("dialogue") or "").strip()
            ua = (h.get("user_action") or "").strip()
            if d:
                dlg_lines.append(d)
            if ua:
                dlg_lines.append(f"{player_label}: {ua}")
        dialogue_log = "\n[최근 대화]\n" + "\n".join(dlg_lines) if dlg_lines else ""

        ct = world_state.get("current_time", {})
        if isinstance(ct, dict):
            year = ct.get("year", "")
            date = ct.get("date", "")
            dow = ct.get("day_of_week", "")
            tp = ct.get("time_period", "")
        else:
            year = date = dow = tp = ""
        time_str = " ".join(filter(None, [year, date, dow, tp])) or "미설정"

        current_site = world_state.get("current_site", {})
        current_region = current_site.get("region", "") if isinstance(current_site, dict) else ""
        current_place = current_site.get("place", "") if isinstance(current_site, dict) else ""
        location_str = " ".join(filter(None, [current_region, current_place])) or "미설정"

        char_text = ""
        if char_states:
            char_text = "\n[등장인물 현재 상태]"
            for cid, s in char_states.items():
                if active_char_ids is not None and cid not in active_char_ids:
                    continue
                char = char_map.get(cid)
                name = (char.get("static") or {}).get("name", cid) if char else cid
                emotion = s.get("emotion", {})
                if isinstance(emotion, dict):
                    emo_str = ", ".join(f"{k}:{v}" for k, v in emotion.items())
                else:
                    emo_str = str(emotion)

                rels = s.get("relationships", {})
                if isinstance(rels, dict) and rels:
                    parts = []
                    for other_id, v in rels.items():
                        other_char = char_map.get(other_id)
                        other_name = (other_char.get("static") or {}).get("name", other_id) if other_char else other_id
                        if isinstance(v, dict):
                            parts.append(
                                f"{other_name}(호의:{v.get('호의', 0)}/악의:{v.get('악의', 0)}"
                                f"/신뢰:{v.get('신뢰', 0)}/두려움:{v.get('두려움', 0)})"
                            )
                        else:
                            parts.append(f"{other_name}:{v:+d}")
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
                for key, label in [("goals", "목적"), ("plans", "계획")]:
                    if s.get(key):
                        char_text += f", {label}={s[key]}"

        event_text = ""
        events_state = world_state.get("events", {})
        possible_ids = set(world_state.get("possible_event_ids", []))

        if events and events_state:
            event_text = "\n[사건 진행 현황]"
            events_map = {e.get("event_id", ""): e for e in events}
            for eid, ev_state in events_state.items():
                stage = ev_state.get("stage", 0.0)
                stage_idx = int(stage)
                stage_name = STAGE_NAMES[stage_idx] if 0 <= stage_idx < len(STAGE_NAMES) else str(stage)
                name = events_map.get(eid, {}).get("name", eid)
                summaries = ev_state.get("stage_summaries", [])
                last_summary = f" (요약: {summaries[-1][:80]})" if summaries else ""
                event_text += f"\n  [{eid}] {name}: {stage_name}(단계{stage:.1f}){last_summary}"

            if possible_ids:
                possible_names = [events_map.get(eid, {}).get("name", eid) for eid in possible_ids]
                event_text += f"\n  [발생가능 사건]: {', '.join(possible_names)}"

        memory_section = f"\n[기억 요약]\n{memory_summary}\n" if memory_summary else ""

        state_text = f"""
[현재 상태]
- 시간: {time_str} | 위치: {location_str}
- 진행 턴: {turn}
{memory_section}- 최근 이야기:{history_text if history_text else " (게임 시작)"}
{char_text}
{event_text}
"""

        if choice_text:
            action = f"\n[{player_label} 반응]\n{choice_text}"
        else:
            action = "\n[게임 시작 - 첫 장면을 시작해주세요]"

        return state_text + dialogue_log + action + "\n\n위 상황에 이어 다음 장면을 JSON으로 생성하세요."

    def build_hint_prompt(
        self,
        choice: dict,
        layer2_state: dict,
        content_context: str,
        characters: list[dict] | None = None,
        active_events: list[dict] | None = None,
        game_language: str = "ko",
    ) -> tuple[str, str]:
        char_map = {c.get("character_id"): c for c in (characters or [])}
        char_states = layer2_state.get("char_states", {})
        parts = []
        for cid, s in char_states.items():
            char = char_map.get(cid)
            name = (char.get("static") or {}).get("name", cid) if char else cid
            emotion = s.get("emotion", {})
            if isinstance(emotion, dict):
                emo_str = "/".join(f"{k}:{v}" for k, v in emotion.items())
            else:
                emo_str = str(emotion)
            rels = s.get("relationships", {})
            rel_parts = []
            if isinstance(rels, dict) and rels:
                for other_id, v in rels.items():
                    other_char = char_map.get(other_id)
                    other_name = (other_char.get("static") or {}).get("name", other_id) if other_char else other_id
                    if isinstance(v, dict):
                        rel_parts.append(
                            f"{other_name}(호의:{v.get('호의', 0)}/악의:{v.get('악의', 0)}"
                            f"/신뢰:{v.get('신뢰', 0)}/두려움:{v.get('두려움', 0)})"
                        )
                    else:
                        rel_parts.append(f"{other_name}:{v:+d}")
            rel_str = "/".join(rel_parts)
            parts.append(f"{name}(감정:{emo_str}" + (f", 관계:{rel_str}" if rel_str else "") + ")")
        char_summary = ", ".join(parts)

        event_strs = []
        for ev in (active_events or [])[:3]:
            cond_parts = []
            focc = ev.get("first_occurrence_condition") or {}
            if focc.get("time"):
                cond_parts.append(f"시간:{focc['time']}")
            if focc.get("character_changes"):
                cond_parts.append("인물변화:" + ", ".join(f"{k}:{v}" for k, v in focc["character_changes"].items()))
            socc = ev.get("second_occurrence_condition") or {}
            for stg in (socc.get("event_stages") or [])[:2]:
                cond_parts.append(f"{stg.get('event_name', stg.get('event_id', ''))} 단계 조건")
            for res in (socc.get("event_results") or [])[:2]:
                cond_parts.append(f"{res.get('event_name', res.get('event_id', ''))} 완료 조건")
            cond_str = ", ".join(cond_parts)
            event_strs.append(f"{ev.get('name', '')}(진행단계:{ev.get('stage', 0)})" + (f" — 트리거조건: {cond_str}" if cond_str else ""))
        active_event_summary = "; ".join(event_strs)

        system = f"""당신은 비주얼 노벨 게임의 힌트 제공자입니다.
주어진 선택지를 선택했을 때 예상되는 결과와, 진행 중인 사건이 다음 단계로 전개되거나 새로운 사건이 발동될 수 있는 트리거 조건에 대해
간접적·암시적으로 한 문장만 제공하세요.
직접적인 결과나 수치, 조건을 그대로 언급하지 마세요. 시적으로 짧게 암시하세요.

세계관: {content_context[:300]}
현재 등장인물 상태: {char_summary}
진행 중인 사건: {active_event_summary or "없음"}
{_LANG_INSTRUCTION.get(game_language, "")}
반드시 JSON으로 응답: {{"hint": "암시 한 문장"}}
"""
        return system, f'선택지: "{choice.get("text", "")}"'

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

[장면 묘사 규칙]
- situation과 dialogue를 합쳐 최대 1200자 이내로 작성하세요.
- situation에는 등장인물의 현재 외관(의상, 표정, 포즈 등) 묘사를 포함하세요.
- situation은 [기억 요약]과 [현재 상태]에 나타난 직전 흐름, player의 선택의 대한 [씬 원문]에 따른 현재 상황입니다. 등장인물의 현재 외관(의상, 표정, 포즈 등) 묘사를 포함하세요.
- dialogue는 situation과 player의 응답에 대해 [씬 원문]을 참조한 등장인물들의 다음 발화나 행동입니다. {dialogue_rule} 각 발화 앞에 화자의 character_id를 붙이세요 (예: "char_a1b2c3d4: 대사와 행동"). 화자가 여러 명이면 줄바꿈으로 구분합니다.
- situation과 dialogue에서 등장인물을 지칭할 때는 실명·호칭·인칭대명사 대신 character_id를 그대로 사용할 것. 화면에 표시될 이름으로의 치환은 서버에서 처리합니다.
- character_id는 반드시 [등장인물] 카드에 명시된 ID를 그대로 사용할 것. 임의로 생성하거나 순번(char_001)으로 대체하지 말 것.
- situation과 dialogue에 등장·발화하는 인물은 [등장인물]에 명시된 인물을 기준으로 합니다. 새로운 인물이 필요하면 [단역 캐릭터 규칙]을 따르세요.

[선택지 규칙]
- choices는 situation과 dialogue에 대한 player의 다음 반응(대사/행동) 선택지입니다.
- choices의 행동·대사 주체는 player({player_ref})로 한정하며, 다른 character_id의 행동·대사·반응을 포함하지 마세요.
- choices는 항상 player의 행동/대사이므로 "character_id:" 같은 주체 표시를 붙이지 마세요.
- choices 텍스트에서 등장인물을 지칭할 때도 character_id를 사용하세요.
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

[사건 단계 시스템]
사건은 0~6 단계로 진행됩니다:
0=미시작, 1=도입, 2=전개, 3=위기, 4=절정, 5=결말, 6=종료(완전히 끝난 사건)
- 가능한 사건 중 시간, 장소, 사건의 결과가 일치하면 event_updates에 activate: true를 반환하세요.
- 우선도(priority): 0=긴급, 1=메인, 2=서브, 3=일상. 긴급 사건은 반드시 진행해야 합니다.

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
      "evt_002": {"activate": true}
    },
    "current_time": {"year": "현재 연도", "date": "월/일", "day_of_week": "요일", "time_period": "새벽|아침|오후|저녁|밤"},
    "current_site": {"region": "현재 지역", "place": "현재 장소"}
  },
  "outcome_description": "이전 행동 결과 묘사 (첫 장면이면 null)",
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
        player_character_ids: list[str] | None = None,
        prev_characters_on_scene: list[dict] | None = None,
    ) -> tuple[str, str]:
        world_state = layer2_state.get("world_state", {})
        active_event_ids = set(world_state.get("active_event_ids", []))

        chars_to_show = self._resolve_active_characters(
            characters, events or [], active_event_ids, scenes_meta,
            prev_characters_on_scene, player_character_ids,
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
            player_character_ids=player_character_ids,
            all_characters=characters,
        )
        user_msg = self._build_user_message(
            layer2_state, events or [], choice_text,
            characters=characters,
            chars_to_show=chars_to_show,
            memory_summary=memory_summary,
            player_nickname=player_nickname,
            scene_chunks=scene_chunks,
        )
        return system, user_msg

    def _resolve_active_characters(
        self,
        characters: list[dict],
        events: list[dict],
        active_event_ids: set,
        scenes_meta: list[dict] | None,
        prev_characters_on_scene: list[dict] | None = None,
        player_character_ids: list[str] | None = None,
    ) -> list[dict]:
        if prev_characters_on_scene:
            onstage_ids = {c.get("character_id", "") for c in prev_characters_on_scene}

            if player_character_ids:
                onstage_ids |= set(player_character_ids)
            else:
                protagonist = next((c for c in characters if c.get("is_protagonist")), None)
                if protagonist:
                    onstage_ids.add(protagonist["character_id"])

            resolved = [c for c in characters if c.get("character_id", "") in onstage_ids]
            if resolved:
                return resolved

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

    def _map_names_to_ids(self, text: str, chars_to_show: list[dict]) -> str:
        """텍스트 내 캐릭터 실명·호칭을 character_id로 치환 (프롬프트 입력 전처리: custom_text, scene_chunk)."""
        if not text:
            return text
        label_to_id: dict[str, str] = {}
        for char in chars_to_show:
            cid = char.get("character_id", "")
            if not cid:
                continue
            static = char.get("static") or {}
            for label in [static.get("name", ""), *(static.get("titles") or [])]:
                if label:
                    label_to_id.setdefault(label, cid)
        for label in sorted(label_to_id, key=len, reverse=True):
            text = text.replace(label, label_to_id[label])
        return text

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
        player_character_ids: list[str] | None = None,
        all_characters: list[dict] | None = None,
    ) -> str:
        label = player_nickname or "주인공"
        protagonist_id = next(
            (c.get("character_id", "") for c in chars_to_show if c.get("is_protagonist")),
            "",
        )
        if is_multiplayer and player_character_ids:
            # 파티/멀티: 주인공이 아닌 각 player가 조작 중인 캐릭터로 한정
            player_ref = ", ".join(player_character_ids)
        else:
            player_ref = protagonist_id or label  # id 우선, 없으면 label 폴백
        if is_multiplayer:
            player_identity = (
                f"player는 {label}(으)로 플레이합니다.\n"
                f"player의 선택지와 입력은 선택 캐릭터({player_ref})의 말 또는 행동입니다."
            )
            dialogue_rule = (
                "dialogue는 씬에 등장하는 모든 캐릭터(player 포함)의 발화를 포함합니다. "
                "단, 이전 발화나 행동을 그대로 반복하지 마세요."
            )
        else:
            player_identity = (
                f"player는 항상 주인공({player_ref})이며 절대 다른 인물로 바뀌지 않습니다.\n"
                f"player의 선택지와 입력은 주인공({player_ref})의 말 또는 행동입니다."
            )
            dialogue_rule = (
                f"dialogue는 player({player_ref})를 제외한 등장인물의 발화입니다. "
                f"player의 혼잣말은 dialogue에 포함하지 말고, 이전 발화의 반복도 포함하지 마세요."
            )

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
            cid = char.get("character_id", "")
            name_revealed = (char_states or {}).get(cid, {}).get(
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

        scene_titles: dict[str, set[str]] = {}
        for chunk in (scene_chunks or []):
            for cname, ctitles in (chunk.get("character_titles") or {}).items():
                scene_titles.setdefault(cname, set()).update(ctitles)

        roster_section = ""
        if all_characters:
            lines = ["\n[전체 캐릭터 목록 — character_id/이름/호칭]"]
            for c in all_characters:
                cid = c.get("character_id", "")
                static = c.get("static") or {}
                name = static.get("name", "")
                if scene_titles.get(name):
                    titles = sorted(scene_titles[name])
                else:
                    titles = [t for t in (static.get("titles") or []) if t and t != name]
                title_str = ", ".join(titles) if titles else "없음"
                lines.append(f"- {cid}: {name} (호칭: {title_str})")
            roster_section = "\n".join(lines)

        event_section = ""
        if events_to_use:
            label = "[진행 중인 사건]"
            ev_lines = [f"\n{label}"]
            for e in events_to_use:
                priority = e.get("priority", 1)
                allow_repeat = e.get("allow_repeat", False)
                triggers = e.get("triggers", {})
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
                    trigger_parts.append(
                        f"위치[{loc.get('character_name')}:{loc.get('location_keyword')}]"
                    )
                trigger_str = f" (발생조건: {', '.join(trigger_parts)})" if trigger_parts else ""
                ev_lines.append(
                    f"- [{e.get('event_id')}] {e.get('name')}{repeat_str} (우선도:{priority}): "
                    f"{e.get('description')}{trigger_str}"
                )
            event_section = "\n".join(ev_lines)

        bg = background or {}
        adult_note = "\n[성인 콘텐츠 허용: 성인용 표현 가능]" if is_adult else ""
        rules_section = f"\n[게임 규칙]\n{game_rules}" if game_rules else ""

        lang_instruction = _LANG_INSTRUCTION.get(game_language, "")
        lang_section = f"\n[언어]\n{lang_instruction}\n" if lang_instruction else ""
        system_prompt = (
            SYSTEM_PROMPT
            .replace("{player_identity}", player_identity)
            .replace("{dialogue_rule}", dialogue_rule)
            .replace("{player_ref}", player_ref)
        )
        return f"""{system_prompt}
{rules_section}
[배경]
시대: {bg.get('era', '')}
{bg.get('description', '')}

[등장인물]
{''.join(char_descriptions)}
{roster_section}
{event_section}{adult_note}{lang_section}"""

    def _build_user_message(
        self,
        layer2_state: dict,
        events: list[dict],
        choice_text: Optional[str],
        characters: list[dict] | None = None,
        chars_to_show: list[dict] | None = None,
        memory_summary: Optional[str] = None,
        player_nickname: str = "",
        scene_chunks: list[dict] | None = None,
    ) -> str:
        turn = layer2_state.get("turn_count", 0)
        history = layer2_state.get("choices_history", [])
        char_states = layer2_state.get("char_states", {})
        world_state = layer2_state.get("world_state", {})
        char_map = {c.get("character_id", ""): c for c in (characters or [])}

        active_char_names: set[str] | None = None
        if chars_to_show:
            active_char_names = {(c.get("static") or {}).get("name", "") for c in chars_to_show}

        recent = history[-5:] if len(history) > 5 else history

        player_label = player_nickname or "주인공"
        history_text = ""
        for h in recent:
            dialogue = h.get("dialogue", "")
            history_text += f"\n  [{h.get('turn')}턴] {player_label}: {h.get('user_action', '')}"
            if dialogue:
                history_text += f" → dialog: {dialogue}"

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
                _c = char_map.get(cid, {})
                name = (_c.get("static") or {}).get("name", cid) if _c else cid
                if active_char_names is not None and name not in active_char_names:
                    continue
                emotion = s.get("emotion", {})
                if isinstance(emotion, dict):
                    emo_str = ", ".join(f"{k}:{v}" for k, v in emotion.items())
                else:
                    emo_str = str(emotion)

                rels = s.get("relationships", {})
                if isinstance(rels, dict) and rels:
                    parts = []
                    for other_id, v in rels.items():
                        _oc = char_map.get(other_id, {})
                        other_name = (_oc.get("static") or {}).get("name", other_id) if _oc else other_id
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
{memory_section}- 최근 5턴:{history_text if history_text else " (게임 시작)"}
{char_text}
{event_text}
"""

        if choice_text:
            mapped_choice_text = self._map_names_to_ids(choice_text, chars_to_show or [])
            action = f"\n[{player_label} 응답]\n{mapped_choice_text}"
            instruction = f"\n\n[{player_label} 응답]에 이어서 다음 situation과 dialog를 JSON으로 생성하세요."
        else:
            action = ""
            instruction = "\n\n첫 장면을 생성하세요."

        scene_section = ""
        if scene_chunks:
            lines = ["\n[씬 원문 — 등장인물은 character_id로 표기됨]"]
            for c in scene_chunks:
                eid = c.get("event_id", "")
                estage = c.get("event_stage", 0.0)
                text = (c.get("text") or "")[:1200]
                text = self._map_names_to_ids(text, chars_to_show or [])
                lines.append(f"[{c.get('scene_id', '')}] 사건:{eid} 단계:{estage}\n{text}")
            scene_section = "\n".join(lines) + "\n"

        return state_text + action + scene_section + instruction

    def build_hint_prompt(
        self,
        choice: dict,
        layer2_state: dict,
        content_context: str,
        characters: list[dict] | None = None,
        active_events: list[dict] | None = None,
        game_language: str = "ko",
    ) -> tuple[str, str]:
        char_states = layer2_state.get("char_states", {})
        char_map_by_id = {c.get("character_id", ""): c for c in (characters or [])}
        parts = []
        for cid, s in char_states.items():
            _c = char_map_by_id.get(cid, {})
            name = (_c.get("static") or {}).get("name", cid) if _c else cid
            emotion = s.get("emotion", {})
            if isinstance(emotion, dict):
                emo_str = "/".join(f"{k}:{v}" for k, v in emotion.items())
            else:
                emo_str = str(emotion)
            rels = s.get("relationships", {})
            rel_parts = []
            if isinstance(rels, dict) and rels:
                for other_id, v in rels.items():
                    _oc = char_map_by_id.get(other_id, {})
                    other_name = (_oc.get("static") or {}).get("name", other_id) if _oc else other_id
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

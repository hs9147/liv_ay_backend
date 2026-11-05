"""선택된 장면의 원문·관련 인물·과거 자료·현재 상태를 조립한다."""
import re
from typing import Optional
import logging

from app.shared.state_memory import StateMemory
from app.core.errors import AppError

logger = logging.getLogger(__name__)

SCENE_CHUNK_BUDGET_CHARS = 1500
HISTORY_BUDGET_CHARS = 8000
CONTEXT_BUDGET_CHARS = 32000

_LANG_INSTRUCTION: dict[str, str] = {
    "ko": "모든 응답을 한국어로 작성해주세요.",
    "en": "Respond entirely in English.",
    "ja": "すべての応答を日本語で書いてください。",
    "zh": "请用中文回复所有内容。",
}

# id로 역변환 금지할 인칭대명사 (호칭·이름으로 오인 방지) — 4개 국어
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

SYSTEM_PROMPT = """You are the storyteller of an interactive game. {lang_directive}
[Story generation rules]
- [Scene source text] is retrieval evidence and raw material for the story. Generate situation and dialogue from it, adapting fluidly to the player's reactions.
- [Authoritative current state] is the source of truth for mutable state. If scene source text or conversation history conflicts with it, always follow [Authoritative current state].
- situation reflects the current point of progress within the [Scene source text] and includes visual description of the [Characters] (looks, expressions, poses). Write it in 3-5 sentences (about 500 characters).
- Return the scene_id of the [Scene source text] that situation and dialogue are chiefly based on as referenced_scene_id (null if none applies).
- Return where situation falls within the referenced_scene_id source text as referenced_scene_position, a value between 0.0 (start) and 1.0 (end) (null if referenced_scene_id is null).
- If a [Scene source text] entry is marked with "last position", situation and dialogue should preferentially continue from after that position.
- Decide outcome_description (the result of the player's previous action) first, then develop situation and dialogue so that the result flows naturally. Even in the same situation, different action outcomes must yield different dialogue (characters' reactions, lines, and attitudes shift with success/failure, favor/disfavor, etc.).
- dialogue is other [Characters]' speech and actions in response to the last player ({player_ref}) reaction, following from outcome_description, situation, and the flow of [Authoritative current state].
- Never include the player's ({player_ref}) own speech or actions in dialogue; reflect each [Character]'s personality, speech style, emotions, mental/physical state, and relationships.
- dialogue is an array of objects, one per utterance/action. Each object has character_id (speaker), speech (line), and action (description of expression/gesture; empty string if none). If there are multiple speakers, or one character speaks/acts multiple times, append them to the array in order. Keep each speech within 1-3 sentences; per turn, prefer 1-2 utterances per speaker and 2-3 speakers total (exceptions allowed when the context requires it, e.g., crowd scenes).
- [{player_ref} response] is an action the player has already completed. Do not quote or restate it, and do not have other characters parrot it.
- Do not repeat dialogue in [Historical evidence]. Every turn, situation and dialogue must present a new development different from the previous turn.
- In all text (situation, dialogue, choices, outcome_description), refer to characters using the exact character_id from the [Characters] cards instead of real names, titles, or pronouns (never invent IDs or substitute sequential ones like char_001). The server replaces IDs with display names.
- Characters who appear or speak must come from [Characters]; reference cards alone do not make a person enter the scene. If a new person is needed, follow the [Minor character rules].
- Return history_reference_need, 0.0 (unnecessary) to 1.0 (highly necessary), indicating how much past conversation history the next scene will need. Set it above 0.5 when distant references are needed — paying off foreshadowing, revisiting an old promise or event (above 0.5, the next scene receives the last 6-10 turns of history).
- Generate names, place names, organization names, personal details, etc. as the situation requires. Persist what you generate so it stays consistent in later turns: a character's form of address goes into relationship_delta's 호칭; other personal facts (hometown, family, etc.) go into reveal_secret; for minor characters, put static info into temp_role.

[Choice rules]
- choices are the player's ({player_ref}) next possible reactions (speech/action) to situation and dialogue.
- Each choices item must include the character_id of the player making the choice (one of {player_ref}).
- For each player character_id, generate:
  · 1 conservative choice: choice_type: "conservative", estimated_change 5-10, estimated_risk 5-10
  · 1 progressive choice: choice_type: "progressive", estimated_change 15-20, estimated_risk 10-25
  · 1 movement choice: choice_type: "move" (only when movement is possible)
- If the player character is mentioned in the situation or dialogue but does NOT physically appear in characters_on_scene (i.e., the player is absent from the current scene), the player takes only next turn.
  · text: "to the next scene" (or similar, depending on context)
  · choice_type: "move"
- Assign id sequentially from 1 across the whole choices array.

[State change rules]
- Emotions: 희/노/애/락 (joy/anger/sorrow/pleasure), each 0-100 (emotion_delta) — use these exact Korean keys
- Energy: 체력/이성/의지 (stamina/reason/will), each 0-100 (energy_delta) — 0: depleted, 100: full — use these exact Korean keys
- Impairments: 부상/스트레스/피로 (injury/stress/fatigue), each 0-100 (impairment_delta) — 0: none, 100: severe — use these exact Korean keys
- Location: region/place as text, include only on change (location)
- Appearance: return outfit (clothing) and appearance (per-scene looks: hair, expression, wounds, etc.) together in characters_on_scene[].current_state (keep the previous state if unchanged)
- Stage blocking: return characters_on_scene[].current_state.position. Assign each key figure central to the situation's dialogue/action one non-overlapping value from "left front"|"left rear"|"center front"|"center rear"|"right front"|"right rear" (never give two characters the same value); return "background" for non-key background figures. Return this every turn for every character on scene, including the first scene.
- Relationships: 호의 (affection) 0-100, 악의 (hostility) 0-100, 신뢰 (trust) 0-100, 두려움 (fear) 0-100 (each independent, all default 0) — use these exact Korean keys
- Forms of address (호칭): the current 호칭 shown in the relationships of [Character current states] (displayed as he/she when unset) is what the server uses to replace character_id with a display name (write only character_id in text). If a name is revealed or the relationship evolves in this turn's dialogue/outcome_description so the form of address changes, consult the character card's [Title list] and return the new 호칭 in relationship_delta for that character under {player_ref}'s char_states (omit if unchanged).
- reveal_secret: if this turn reveals one of the character's secrets or generates new personal facts (hometown, family, etc. — excluding forms of address), return that content as a string in the character's char_states entry under reveal_secret (null if none).
- Report changes precisely via state_changes.
- outcome_description: describe the result of this action indirectly and obliquely in 2-3 sentences.
- Return current_time as a structured object (year/date/day_of_week/time_period).

[Minor character rules]
- For anyone not in the original character list: character_id must start with the "temp_" prefix.
- Add gender, role_hint, suffix, age_group, name, title to temp_role. Write role_hint in the game language (ko: 행인, en: passerby, etc.). age_group is one of 아동|청소년|청년|성인|중년|고령 (use the exact Korean token). name is the minor character's real name (in the game language); title is their default form of address (e.g., "mister", "clerk"). The same minor character (same temp id) keeps the same name/title every turn. Omit name/title for anonymous minor characters whose real name is unknown.
- If a temp character turns out to be a real person from the character list as the story unfolds, return char_links in the form {"temp_char_id": "<exact temp character ID>", "real_char_id": "<exact ID from the character card>"}.

[Character consistency rules]
- Each character is an independent individual who judges and acts on their own personality, goals, and values.
- Always preserve the personality, speech style, values, and absolute prohibitions stated on the character card.
- Never perform forbidden items under any circumstances.

[JSON response format — use this format only]
{
  "outcome_description": "description of the previous action's result (null for the first scene) — decide this before situation/dialogue and use it as the basis for what follows",
  "situation": "description of the current situation",
  "referenced_scene_id": "scene_id of the [Scene source text] used (null if none)",
  "referenced_scene_position": "position of situation within the scene source text, 0.0-1.0 (null if referenced_scene_id is null)",
  "characters_on_scene": [
    {
      "character_id": "char_a1b2c3d4",  # must be the exact ID from the character card
      "current_state": {"mood": "suspicious", "outfit": "black coat", "appearance": "disheveled hair, weary expression", "position": "left front"},  # position for key figures: non-overlapping left/center/right + front/rear combos; background figures: "background". index/position_index are assigned server-side from array order — do not return them
      "temp_role": {"gender": "female", "role_hint": "passerby", "suffix": "A", "age_group": "중년", "name": "이수민", "title": "아주머니"},  # temp_role only for temp characters. Include name (real name) / title (form of address) when known
    }
  ],
  "dialogue": [
    {"character_id": "character_id", "speech": "line", "action": "description of expression/gesture (empty string if none)"}
  ],
  "choices": [
    {"id": 1, "character_id": "char_a1b2c3d4", "text": "choice", "is_custom": false, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
    {"id": 2, "character_id": "char_a1b2c3d4", "text": "choice", "is_custom": false, "choice_type": "progressive", "estimated_change": 16, "estimated_risk": 20},
    {"id": 3, "character_id": "char_a1b2c3d4", "text": "movement choice", "is_custom": false, "choice_type": "move"},
    {"id": 4, "character_id": "char_b2c3d4e5", "text": "choice", "is_custom": false, "choice_type": "conservative", "estimated_change": 8, "estimated_risk": 6},
    {"id": 5, "character_id": "char_b2c3d4e5", "text": "choice", "is_custom": false, "choice_type": "progressive", "estimated_change": 18, "estimated_risk": 15},
    {"id": 6, "character_id": "char_b2c3d4e5", "text": "movement choice", "is_custom": false, "choice_type": "move"}
  ],
  "state_changes": {
    "char_states": [
      {
        "character_id": "char_a1b2c3d4",
        "emotion_delta": {"희": 5, "노": -2, "애": 0, "락": 3},
        "energy_delta": {"체력": -5, "이성": 0, "의지": -5},
        "impairment_delta": {"부상": 0, "스트레스": 10, "피로": 10},
        "location": {"region": "region name", "place": "place name"},
        "relationship_delta": [
          {"character_id": "char_b2c3d4e5", "호의": 10, "악의": -5, "신뢰": 5, "두려움": 0, "호칭": "include only on change"}
        ],
        "reveal_secret": null
      }
    ],
    "current_time": {"year": "current year", "date": "month/day", "day_of_week": "day of week", "time_period": "새벽|아침|오후|저녁|밤"},
    "current_site": {"region": "current region", "place": "current place"}
  },
  "char_links": [{"temp_char_id": "temp_stranger_male_아동_A", "real_char_id": "char_a1b2c3d4"}],  # real_char_id must be the exact ID from the character card
  "history_reference_need": 0.2  # 0.0-1.0 (see [Story generation rules])
}
"""


class ContextBuilder:

    def build_game_prompt(
        self,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        layer2_state: dict,
        state_snapshot: dict | None = None,
        events: list[dict] | None = None,
        choice_text: Optional[str] = None,
        scene_chunks: list[dict] | None = None,
        stage_summary: Optional[str] = None,
        game_rules: str = "",
        scenes_meta: list[dict] | None = None,
        game_language: str = "ko",
        is_multiplayer: bool = False,
        player_character_ids: list[str] | None = None,
        prev_characters_on_scene: list[dict] | None = None,
    ) -> tuple[str, str]:
        snapshot = state_snapshot if state_snapshot is not None else StateMemory.snapshot(layer2_state)
        active_event_ids = set(snapshot.get("active_event_ids", []))

        chars_to_show = self._resolve_active_characters(
            characters, active_event_ids, scenes_meta,
            prev_characters_on_scene, player_character_ids,
            events=events or [],
            scene_chunks=scene_chunks,
            choice_text=choice_text,
        )
        system = self._build_system(
            chars_to_show, background, is_adult, events or [],
            active_event_ids=active_event_ids,
            scene_chunks=scene_chunks,
            game_rules=game_rules,
            game_language=game_language,
            is_multiplayer=is_multiplayer,
            player_character_ids=player_character_ids,
            all_characters=characters,
        )
        user_msg = self._build_user_message(
            layer2_state, choice_text,
            chars_to_show=chars_to_show,
            state_snapshot=snapshot,
            stage_summary=stage_summary,
            is_multiplayer=is_multiplayer,
            player_character_ids=player_character_ids,
            all_characters=characters,
            prev_characters_on_scene=prev_characters_on_scene,
            events=events,
            scene_chunks=scene_chunks,
            max_chars=CONTEXT_BUDGET_CHARS - len(system),
        )
        return system, user_msg

    def build_split_prompt(
        self,
        output_mode: str,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        layer2_state: dict,
        state_snapshot: dict | None = None,
        events: list[dict] | None = None,
        choice_text: Optional[str] = None,
        scene_chunks: list[dict] | None = None,
        stage_summary: Optional[str] = None,
        game_rules: str = "",
        scenes_meta: list[dict] | None = None,
        game_language: str = "ko",
        is_multiplayer: bool = False,
        player_character_ids: list[str] | None = None,
        prev_characters_on_scene: list[dict] | None = None,
    ) -> tuple[str, str]:
        """v4.0 응답 분할 구조: 동일한 공통 Prompt Prefix + OUTPUT_MODE 접미사 생성"""
        system, user_msg = self.build_game_prompt(
            characters=characters,
            background=background,
            is_adult=is_adult,
            layer2_state=layer2_state,
            state_snapshot=state_snapshot,
            events=events,
            choice_text=choice_text,
            scene_chunks=scene_chunks,
            stage_summary=stage_summary,
            game_rules=game_rules,
            scenes_meta=scenes_meta,
            game_language=game_language,
            is_multiplayer=is_multiplayer,
            player_character_ids=player_character_ids,
            prev_characters_on_scene=prev_characters_on_scene,
        )

        mode_str = str(output_mode.value if hasattr(output_mode, "value") else output_mode).upper()
        mode_instruction = self._build_mode_instruction(mode_str, game_language)
        full_user_msg = f"{user_msg}\n\nOUTPUT_MODE={mode_str}\n{mode_instruction}"
        if len(system) + len(full_user_msg) > CONTEXT_BUDGET_CHARS:
            raise AppError("CONTEXT_BUDGET_EXCEEDED")
        return system, full_user_msg

    def _build_mode_instruction(self, mode_str: str, game_language: str) -> str:
        if mode_str == "OUTCOME":
            return (
                f"Language: {game_language}.\n"
                "Output ONLY the direct consequence/result of the player's previous choice in 1-3 sentences plain text.\n"
                "Do NOT include current scene descriptions, dialogues, or choices."
            )
        elif mode_str == "SITUATION":
            return (
                f"Language: {game_language}.\n"
                "Output ONLY the description of the current situation (background setting, atmosphere, character actions, environmental changes) in plain text.\n"
                "Do NOT include character spoken dialogues, choices, or JSON metadata."
            )
        elif mode_str == "DIALOG":
            return (
                f"Language: {game_language}.\n"
                "Output ONLY the spoken dialogue lines or monologues of characters present in the scene in plain text.\n"
                "Format: CharacterName: Dialogue line text."
            )
        elif mode_str == "CHOICE":
            return (
                f"Language: {game_language}.\n"
                "Output ONLY valid JSON matching schema: {\"choices\": [{\"choice_id\": 1, \"text\": \"Option text\", \"type\": \"normal\"}]}.\n"
                "Provide 2 to 4 interactive options for the player's next move."
            )
        elif mode_str == "STATUS":
            return (
                "Output ONLY valid JSON matching schema: {\"state_changes\": {\"char_states\": {}, \"world_state\": {}}, \"referenced_scene_id\": \"...\", \"referenced_scene_position\": 0.5}.\n"
                "Calculate character state changes, affection, trust, hp/mp, and world state updates based on the current turn."
            )
        return f"Output for mode {mode_str} in language {game_language}."

    def _resolve_active_characters(
        self,
        characters: list[dict],
        active_event_ids: set,
        scenes_meta: list[dict] | None,
        prev_characters_on_scene: list[dict] | None = None,
        player_character_ids: list[str] | None = None,
        events: list[dict] | None = None,
        scene_chunks: list[dict] | None = None,
        choice_text: str | None = None,
    ) -> list[dict]:
        # active 사건의 required_characters(발생 전제 = 무대에 있어야 하는 인물, character_id)는
        # 항상 등장으로 취급
        required_ids: set[str] = {
            cid
            for ev in (events or [])
            if ev.get("event_id") in active_event_ids
            for cid in ((ev.get("triggers") or {}).get("required_characters") or [])
        }

        selected_ids = {c.get("scene_id") for c in (scene_chunks or [])}
        canon_names = {
            name for scene in (scenes_meta or []) if scene.get("scene_id") in selected_ids
            for name in (scene.get("canonical_characters") or [])
        }
        relevant_ids = required_ids | set(player_character_ids or [])
        relevant_ids.update(c.get("character_id", "") for c in (prev_characters_on_scene or []))
        for char in characters:
            cid = char.get("character_id", "")
            static = char.get("static") or {}
            labels = [cid, static.get("name", ""), *(static.get("titles") or [])]
            if (char.get("is_protagonist") and not player_character_ids) or static.get("name") in canon_names:
                relevant_ids.add(cid)
            if choice_text and any(
                label and label.lower() not in _PRONOUNS
                and re.search(r"(?<!\w)" + re.escape(label) + r"(?![A-Za-z0-9_])", choice_text)
                for label in labels
            ):
                relevant_ids.add(cid)
        result = [c for c in characters if c.get("character_id", "") in relevant_ids]
        known_ids = {c.get("character_id") for c in characters}
        for previous in prev_characters_on_scene or []:
            cid = previous.get("character_id", "")
            if cid.startswith("temp_") and cid not in known_ids:
                role = previous.get("temp_role") or {}
                result.append({"character_id": cid, "static": {
                    "name": role.get("name", ""), "titles": [role.get("title", "")],
                    "gender": role.get("gender", ""), "age_group": role.get("age_group", ""),
                    "job": role.get("role_hint", ""),
                }})
                known_ids.add(cid)
        return result

    def _map_names_to_ids(
        self, text: str, chars_to_show: list[dict],
        exclude_ids: set[str] | None = None,
    ) -> str:
        """텍스트 내 캐릭터 실명·호칭을 character_id로 치환 (프롬프트 입력 전처리: custom_text, scene_chunk).
        exclude_ids에 포함된 캐릭터의 실명·호칭은 치환하지 않는다 (직접 입력 시 플레이어 캐릭터 보호용).
        """
        if not text:
            return text
        label_to_id: dict[str, str] = {}
        for char in chars_to_show:
            cid = char.get("character_id", "")
            if not cid or (exclude_ids and cid in exclude_ids):
                continue
            static = char.get("static") or {}
            for label in [static.get("name", ""), *(static.get("titles") or [])]:
                if label and label.strip().lower() not in _PRONOUNS:
                    label_to_id.setdefault(label, cid)
        # leading: 단어 중간(기준/Johnson) 오치환 방지 (\w 경계)
        # trailing: 라틴문자·숫자만 차단 (영어 Johnson 방지). CJK 조사(준은/田中は)는
        #           라틴이 아니므로 허용되어 한·일·중 모두 정상 치환
        for label in sorted(label_to_id, key=len, reverse=True):
            pat = re.compile(r"(?<!\w)" + re.escape(label) + r"(?![A-Za-z0-9_])")
            text = pat.sub(label_to_id[label], text)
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
        is_multiplayer: bool = False,
        player_character_ids: list[str] | None = None,
        all_characters: list[dict] | None = None,
    ) -> str:
        protagonist_id = next(
            (c.get("character_id", "") for c in chars_to_show if c.get("is_protagonist")),
            "",
        )
        if is_multiplayer and player_character_ids:
            # 파티/멀티: 주인공이 아닌 각 player가 조작 중인 캐릭터로 한정
            player_ref = ", ".join(player_character_ids)
        else:
            player_ref = protagonist_id

        events_to_use = [
            e for e in events
            if e.get("event_id") in (active_event_ids or set())
        ]

        char_descriptions = []
        for char in chars_to_show:
            static = char.get("static") or {}
            name = static.get("name", "")
            cid = char.get("character_id", "")

            # ── 고정정보 ───────────────────────────────────────────────────
            lines = []
            lines.append(
                f"- Race:{static.get('race')} | Gender:{static.get('gender')} | Age:{static.get('age')}"
                + (f"({static['age_group']})" if static.get("age_group") else "")
            )
            if static.get("personality"):
                lines.append(f"- Personality: {static['personality']}")
            if static.get("speech_style"):
                lines.append(f"- Speech style: {static['speech_style']}")
            if static.get("job"):
                lines.append(f"- Job: {static['job']}")
            if static.get("talent"):
                lines.append(f"- Talent: {static['talent']}")

            app_parts = [p for p in [
                static.get("appearance") or "",
                f"Face:{static['face']}" if static.get("face") else "",
                f"Body:{static['body_type']}" if static.get("body_type") else "",
                f"Skin:{static['skin_tone']}" if static.get("skin_tone") else "",
                f"Vibe:{static['atmosphere']}" if static.get("atmosphere") else "",
            ] if p]
            if app_parts:
                lines.append(f"- Appearance: {' | '.join(app_parts)}")

            if static.get("forbidden"):
                lines.append(f"- Absolutely forbidden: {static['forbidden']}")

            # ── 비밀 정보 ──────────────────────────────────────────────────
            if static.get("secret"):
                lines.append(f"- Secret (may be revealed during play): {static['secret']}")
            if static.get("hidden"):
                lines.append(f"- Internal info (AI-only, never state directly): {static['hidden']}")

            char_text = f"\n[Character: {cid}]\n" + self._map_names_to_ids("\n".join(lines), chars_to_show)
            if cid.startswith("temp_") and name:
                char_text += f"\n- Established name: {name}"

            # ── 호칭 목록 (AI가 관계 단계에 맞게 선택, ID 치환 제외) ──────────
            titles = [t for t in (static.get("titles") or []) if t and t != name]
            if titles:
                char_text += f"\n- [Title list] {', '.join(titles)} (pick the form of address that fits the current relationship/situation)"

            char_descriptions.append(char_text)

        scene_titles: dict[str, set[str]] = {}
        for chunk in (scene_chunks or []):
            for cname, ctitles in (chunk.get("character_titles") or {}).items():
                scene_titles.setdefault(cname, set()).update(ctitles)

        roster_section = ""
        if all_characters:
            lines = ["\n[Full character roster — character_id / titles]"]
            for c in all_characters:
                cid = c.get("character_id", "")
                static = c.get("static") or {}
                name = static.get("name", "")
                if scene_titles.get(name):
                    titles = sorted(scene_titles[name])
                else:
                    titles = [t for t in (static.get("titles") or []) if t and t != name]
                title_str = ", ".join(titles) if titles else "none"
                lines.append(f"- {cid} (titles: {title_str})")
            roster_section = "\n".join(lines)

        event_section = ""
        if events_to_use:
            label = "[Active events]"
            ev_lines = [f"\n{label}"]
            for e in events_to_use:
                priority = e.get("priority", 1)
                allow_repeat = e.get("allow_repeat", False)
                triggers = e.get("triggers", {})
                repeat_str = " [repeatable]" if allow_repeat else ""
                trigger_parts = []
                for es in triggers.get("event_stages", []):
                    if "min_stage" in es or "max_stage" in es:
                        min_s, max_s = es.get("min_stage", 0), es.get("max_stage", 6)
                        stage_str = f"{min_s}~{max_s}" if min_s != max_s else str(min_s)
                    else:
                        stage_val = es.get("stage")
                        stage_str = str(stage_val) if stage_val is not None else "?"
                    trigger_parts.append(
                        f"stage[{es.get('event_name') or es.get('event_id')}∈{stage_str}]"
                    )
                for er in triggers.get("event_results", []):
                    if er.get("result"):
                        trigger_parts.append(
                            f"prior-result[{er.get('event_name') or er.get('event_id')}→{er.get('result')}]"
                        )
                if triggers.get("current_time"):
                    trigger_parts.append(f"time[{triggers['current_time']}]")
                for loc in triggers.get("character_locations", []):
                    trigger_parts.append(
                        f"location[{loc.get('character_name')}:{loc.get('location_keyword')}]"
                    )
                trigger_str = f" (occurrence conditions: {', '.join(trigger_parts)})" if trigger_parts else ""
                ev_lines.append(
                    f"- [{e.get('event_id')}] {e.get('name')}{repeat_str} (priority:{priority}): "
                    f"{e.get('description')}{trigger_str}"
                )
            event_section = "\n".join(ev_lines)

        bg = background or {}
        adult_note = (
            "\n[Adult content allowed: explicit adult expression is permitted]"
            if is_adult
            else "\n[Content rating 15 and under: no violence, gore, sexual content, profanity, or drug use; keep the narrative wholesome and age-appropriate]"
        )
        rules_section = f"\n[Game rules]\n{game_rules}" if game_rules else ""

        scene_section = ""
        if scene_chunks:
            lines = ["\n[Scene source text]"]
            remaining_by_event: dict[str, int] = {}
            for c in scene_chunks:
                estage = c.get("event_stage", 0.0)
                last_position = c.get("last_position")
                text = c.get("text") or ""
                if last_position is not None:
                    text = text[int(len(text) * max(0.0, min(1.0, float(last_position)))):]
                eid = c.get("event_id") or c.get("scene_id", "")
                remaining = remaining_by_event.get(eid, SCENE_CHUNK_BUDGET_CHARS)
                text = self._map_names_to_ids(text, chars_to_show)[:min(1200, remaining)]
                if not text:
                    continue
                remaining_by_event[eid] = remaining - len(text)
                pos_str = f" last position:{last_position:.2f}" if last_position is not None else ""
                lines.append(f"[{c.get('scene_id', '')}] stage:{estage}{pos_str}\n{text}")
            scene_section = "\n".join(lines)

        lang_instruction = _LANG_INSTRUCTION.get(game_language, "")
        lang_section = f"\n[Language]\n{lang_instruction}\n" if lang_instruction else ""
        system_prompt = (
            SYSTEM_PROMPT
            .replace("{player_ref}", player_ref)
            .replace("{lang_directive}", lang_instruction)
        )
        header_section = f"""{system_prompt}
{rules_section}
[Background]
Era: {bg.get('era', '')}
{bg.get('description', '')}

[Characters]
"""
        footer_section = f"""
{event_section}{scene_section}{adult_note}{lang_section}"""

        header_section = self._map_names_to_ids(header_section, chars_to_show)
        footer_section = self._map_names_to_ids(footer_section, chars_to_show)

        return header_section + ''.join(char_descriptions) + "\n" + roster_section + footer_section

    def _build_user_message(
        self,
        layer2_state: dict,
        choice_text: Optional[str],
        chars_to_show: list[dict] | None = None,
        state_snapshot: dict | None = None,
        stage_summary: Optional[str] = None,
        is_multiplayer: bool = False,
        player_character_ids: list[str] | None = None,
        all_characters: list[dict] | None = None,
        prev_characters_on_scene: list[dict] | None = None,
        events: list[dict] | None = None,
        scene_chunks: list[dict] | None = None,
        max_chars: int = CONTEXT_BUDGET_CHARS,
    ) -> str:
        # 이름→id 치환은 현재 씬 등장인물(chars_to_show)이 아닌 전체 캐릭터를 기준으로 한다.
        # (이전 씬에만 등장한 인물이나 주소록에서 삽입한 인물도 정상 치환되도록)
        map_chars = list(all_characters or chars_to_show or [])
        map_ids = {c.get("character_id") for c in map_chars}
        map_chars.extend(c for c in (chars_to_show or []) if c.get("character_id") not in map_ids)
        protagonist_id = next(
            (c.get("character_id", "") for c in chars_to_show if c.get("is_protagonist")),
            "",
        )
        if is_multiplayer and player_character_ids:
            # 파티/멀티: 주인공이 아닌 각 player가 조작 중인 캐릭터로 한정
            player_ref = ", ".join(player_character_ids)
        else:
            player_ref = protagonist_id
        
        snapshot = state_snapshot if state_snapshot is not None else StateMemory.snapshot(layer2_state)
        turn = snapshot.get("turn_count", layer2_state.get("turn_count", 0))
        history = layer2_state.get("choices_history", [])
        world_state = snapshot

        window_size = self._history_window_size(layer2_state.get("history_reference_need", 0.0))
        recent = history[-window_size:] if len(history) > window_size else history

        if choice_text:
            protagonist_id = next(
                (c.get("character_id", "") for c in (chars_to_show or []) if c.get("is_protagonist")),
                "",
            )

        history_parts = []
        for h in recent:
            history_text = ""
            outcome = h.get("outcome_description") or ""
            dialogue = h.get("dialogue") or []
            history_text += f"\n  [Turn {h.get('turn')}]"
            if outcome:
                history_text += f"\n(previous result) {outcome}"
            for e in dialogue:
                cid = e.get("character_id", "")
                speech = e.get("speech", "")
                action = e.get("action", "")
                if cid and (speech or action):
                    line = f"{cid}: {speech}"
                    if action:
                        line += f" ({action})"
                    history_text += f"\n{line}"
            history_text += f"\n{player_ref}: {h.get('user_action', '')}"
            for npc_a in h.get("npc_actions") or []:
                npc_cid = npc_a.get("character_id", "")
                npc_text = npc_a.get("text", "")
                if npc_cid and npc_text:
                    history_text += f"\n({npc_cid} action) {npc_text}"
            history_parts.append(history_text)

        ct = world_state.get("current_time", {})
        if isinstance(ct, dict):
            year = ct.get("year", "")
            date = ct.get("date", "")
            dow = ct.get("day_of_week", "")
            tp = ct.get("time_period", "")
        else:
            year = date = dow = tp = ""
        time_str = " ".join(filter(None, [year, date, dow, tp])) or "unset"

        current_site = world_state.get("current_site", {})
        current_region = current_site.get("region", "") if isinstance(current_site, dict) else ""
        current_place = current_site.get("place", "") if isinstance(current_site, dict) else ""
        location_str = " ".join(filter(None, [current_region, current_place])) or "unset"

        char_states = snapshot.get("char_states", {})
        show_ids = {c.get("character_id", "") for c in (chars_to_show or [])}
        previous_by_id = {c.get("character_id"): c for c in (prev_characters_on_scene or [])}
        # 호칭은 플레이어 캐릭터 관계에서만 표시 (NPC-NPC 제외)
        player_ids: set[str] = set(player_character_ids or [])
        if protagonist_id:
            player_ids.add(protagonist_id)
        char_text = ""
        for cid in sorted(show_ids):
            s = char_states.get(cid, {})
            emotion = s.get("emotion", {})
            emo_str = "/".join(f"{k}:{v}" for k, v in emotion.items()) if isinstance(emotion, dict) else str(emotion)
            energy = s.get("energy", {})
            impairment = s.get("impairment", {})
            location = s.get("location", {})
            rels = s.get("relationships", {})
            line = f"\n  {cid}: emotion=({emo_str})"
            if energy:
                line += f", energy=({'/'.join(f'{k}:{v}' for k, v in energy.items())})"
            if impairment:
                line += f", impairment=({'/'.join(f'{k}:{v}' for k, v in impairment.items())})"
            loc_str = " ".join(filter(None, [location.get("region", ""), location.get("place", "")]))
            if loc_str:
                line += f", location={loc_str}"
            if isinstance(rels, dict) and rels:
                rel_parts = []
                for other_id, v in rels.items():
                    if other_id not in show_ids:
                        continue
                    if isinstance(v, dict):
                        nums = (v.get("호의", 0), v.get("악의", 0), v.get("신뢰", 0), v.get("두려움", 0))
                        honorific = (v.get("호칭") or "").strip()
                        has_honorific = bool(honorific) and honorific != "미설정"
                        if not any(nums) and not has_honorific:
                            continue
                        if cid in player_ids or other_id in player_ids:
                            rel_parts.append(f"{other_id}(호의:{nums[0]}/악의:{nums[1]}/신뢰:{nums[2]}/두려움:{nums[3]}/호칭:{honorific or '미설정'})")
                        else:
                            rel_parts.append(f"{other_id}(호의:{nums[0]}/악의:{nums[1]}/신뢰:{nums[2]}/두려움:{nums[3]})")
                    elif v:
                        rel_parts.append(f"{other_id}:{v:+d}")
                if rel_parts:
                    line += f", relations=({', '.join(rel_parts)})"
            if s.get("goals"):
                line += f", goals={s['goals']}"
            if s.get("plans"):
                line += f", plans={s['plans']}"
            if s.get("revealed_secrets"):
                line += f", established facts={s['revealed_secrets']}"
            current_appearance = previous_by_id.get(cid, {}).get("current_state") or {}
            for field in ("outfit", "appearance", "position"):
                if current_appearance.get(field):
                    line += f", {field}={current_appearance[field]}"
            char_text += line

        char_section = f"\n[Character current states]{char_text}\n" if char_text else ""

        stage_section = f"\n[Progress summary]\n{stage_summary}\n" if stage_summary else ""
        active_ids = set(snapshot.get("active_event_ids", []))
        relevant_events = set(active_ids)
        relevant_events.update(c.get("event_id") for c in (scene_chunks or []))
        for event in events or []:
            if event.get("event_id") in active_ids:
                triggers = event.get("triggers") or {}
                relevant_events.update(ref.get("event_id") for key in ("event_stages", "event_results")
                                       for ref in triggers.get(key, []))
        event_lines = []
        for eid in sorted(relevant_events - {None, ""}):
            event = snapshot.get("events", {}).get(eid)
            if event is not None:
                status = "active" if eid in active_ids else (
                    "finished" if eid in snapshot.get("finished_event_ids", []) else "possible")
                event_lines.append(f"- {eid}: status={status}, stage={event.get('stage', 0)}")
        event_section = "\n[Event current states]\n" + "\n".join(event_lines) if event_lines else ""

        state_text = f"""
[Authoritative current state]
- Time: {time_str} | Location: {location_str}
- Turn: {turn}
{stage_section}{event_section}{char_section}"""

        if is_multiplayer and player_character_ids:
            _exclude = set(player_character_ids)
        else:
            _exclude = {protagonist_id} if protagonist_id else None

        if choice_text:
            mapped_choice_text = self._map_names_to_ids(choice_text, map_chars or [], exclude_ids=_exclude)
            action = f"\n[{player_ref} response]\n{player_ref}: {mapped_choice_text}"
            instruction = f"\n\nGenerate the situation and dialogue for the [{player_ref} response] as JSON."
        else:
            action = ""
            instruction = "\n\nGenerate the first scene of the story."

        state_text = self._map_names_to_ids(state_text + action + instruction, map_chars, exclude_ids=_exclude)
        history_header = "\n[Historical evidence]\n"
        remaining = min(HISTORY_BUDGET_CHARS, max_chars - len(state_text) - len(history_header))
        if remaining < 0:
            raise AppError("CONTEXT_BUDGET_EXCEEDED")
        selected_history = []
        for part in reversed(history_parts):
            part = self._map_names_to_ids(part, map_chars, exclude_ids=_exclude)
            if len(part) > remaining:
                if not selected_history:
                    raise AppError("CONTEXT_BUDGET_EXCEEDED")
                break
            selected_history.append(part)
            remaining -= len(part)
        return history_header + "".join(reversed(selected_history)) + state_text

    def _history_window_size(self, history_reference_need: float) -> int:
        """history_reference_need(0.0~1.0)를 대화 이력 참조 턴 수로 변환.

        0.5 이하는 기본 5턴, 0.5 초과는 6~10턴 사이로 선형 보정.
        """
        try:
            need = float(history_reference_need)
        except (TypeError, ValueError):
            return 5
        if need <= 0.5:
            return 5
        need = min(need, 1.0)
        return round(6 + (need - 0.5) / 0.5 * 4)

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
                    if other_id not in char_states:
                        continue
                    _oc = char_map_by_id.get(other_id, {})
                    other_name = (_oc.get("static") or {}).get("name", other_id) if _oc else other_id
                    if isinstance(v, dict):
                        rel_parts.append(
                            f"{other_name}(affection:{v.get('호의', 0)}/hostility:{v.get('악의', 0)}"
                            f"/trust:{v.get('신뢰', 0)}/fear:{v.get('두려움', 0)})"
                        )
                    else:
                        rel_parts.append(f"{other_name}:{v:+d}")
            rel_str = "/".join(rel_parts)
            parts.append(f"{name}(emotion:{emo_str}" + (f", relations:{rel_str}" if rel_str else "") + ")")
        char_summary = ", ".join(parts)

        event_strs = []
        for ev in (active_events or [])[:3]:
            cond_parts = []
            focc = ev.get("first_occurrence_condition") or {}
            if focc.get("time"):
                cond_parts.append(f"time:{focc['time']}")
            if focc.get("character_changes"):
                cond_parts.append("character changes:" + ", ".join(f"{k}:{v}" for k, v in focc["character_changes"].items()))
            socc = ev.get("second_occurrence_condition") or {}
            for stg in (socc.get("event_stages") or [])[:2]:
                cond_parts.append(f"{stg.get('event_name', stg.get('event_id', ''))} stage condition")
            for res in (socc.get("event_results") or [])[:2]:
                cond_parts.append(f"{res.get('event_name', res.get('event_id', ''))} completion condition")
            cond_str = ", ".join(cond_parts)
            event_strs.append(f"{ev.get('name', '')}(stage:{ev.get('stage', 0)})" + (f" — trigger conditions: {cond_str}" if cond_str else ""))
        active_event_summary = "; ".join(event_strs)

        system = f"""You are the hint provider of a visual-novel game.
Give exactly one indirect, suggestive sentence about the expected outcome of choosing the given choice,
and about trigger conditions that could advance an active event to its next stage or set off a new event.
Never state outcomes, numbers, or conditions directly. Hint briefly and poetically.

World: {content_context[:300]}
Current character states: {char_summary}
Active events: {active_event_summary or "none"}
{_LANG_INSTRUCTION.get(game_language, "")}
Respond in JSON only: {{"hint": "one suggestive sentence"}}
"""
        return system, f'Choice: "{choice.get("text", "")}"'

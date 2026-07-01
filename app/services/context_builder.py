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
import re
from typing import Optional
import logging

logger = logging.getLogger(__name__)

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

SYSTEM_PROMPT = """당신은 인터렉티브 게임의 스토리텔러입니다. {lang_directive}
[스토리 생성 규칙]
- [씬 원문]은 스토리의 원재료입니다. situation과 dialogue는 씬 원문을 바탕으로 생성되며, player의 반응에 따라 유동적으로 변화합니다.
- situation은 [씬 원문] 중의 진행 상황을 반영하며, [등장인물]의 외모·표정·포즈 등 시각적 묘사를 포함합니다. 3~5문장 이내(약 500자)로 작성하세요.
- situation과 dialogue의 주된 근거가 된 [씬 원문]의 scene_id를 referenced_scene_id로 반환하세요 (해당하는 것이 없으면 null).
- situation이 referenced_scene_id 씬 원문의 어느 위치에 해당하는지 0.0(시작)~1.0(끝) 사이 값으로 referenced_scene_position에 반환하세요 (referenced_scene_id가 null이면 null).
- [씬 원문]에 "이전 진행 위치"가 표시된 경우, situation과 dialogue는 해당 위치 이후의 전개를 우선 반영합니다.
- outcome_description(player의 직전 행동 결과)을 먼저 정하고, situation과 dialogue는 그 결과가 자연스럽게 이어지도록 전개하세요. 같은 상황이라도 행동 결과가 다르면 dialogue도 달라져야 합니다 (성공/실패, 호감/반감 등 결과에 따라 등장인물의 반응·대사·태도가 변화).
- dialogue는 outcome_description과 situation, [현재 상태]의 흐름에서 마지막 player({player_ref})의 반응에 대한 다른 [등장인물]의 발화나 행동입니다.
- player({player_ref}) 자신의 발화나 행동은 dialogue에 포함하지 않고, [등장인물]의 성격·말투·감정·정신·신체상태·관계를 반영합니다.
- dialogue는 발화/행동 단위의 객체 배열입니다. 각 객체는 character_id(화자), speech(대사), action(표정·몸짓 등 행동 묘사, 없으면 빈 문자열)로 구성합니다. 화자가 여러 명이거나 한 인물이 여러 차례 발화·행동하면 순서대로 배열에 추가하세요. 각 speech는 1~3문장 이내로 작성하고, 한 턴에 화자별 발화는 1~2회, 등장 화자는 2~3명 이내를 권장합니다(군중·집단 장면 등 맥락상 필요한 경우 예외).
- [{player_ref} 응답]은 player가 이미 완료한 행동입니다. 이를 그대로 인용·재서술하거나 다른 등장인물이 따라 말하게 하지 마세요.
- [현재 상태]의 대화 이력에 등장한 dialogue를 그대로 반복하지 마세요. 매 턴 situation과 dialogue는 이전 턴과 다른 새로운 전개를 제시해야 합니다.
- 모든 텍스트(situation·dialogue·choices·outcome_description)에서 등장인물을 지칭할 때는 실명·호칭·인칭대명사 대신 [등장인물] 카드에 명시된 character_id를 그대로 사용할 것(임의 생성·순번 char_001 대체 금지). 화면에 표시될 이름으로의 치환은 서버에서 처리합니다.
- situation과 dialogue에 등장·발화하는 인물은 [등장인물]에 명시된 인물을 기준으로 합니다. 새로운 인물이 필요하면 [단역 캐릭터 규칙]을 따르세요.
- 다음 장면 생성 시 과거 대화 이력 참조가 얼마나 필요한지 0.0(불필요)~1.0(매우 필요)으로 history_reference_need에 반환하세요. 복선 회수, 오래 전 약속·사건의 재언급처럼 먼 과거 참조가 필요하면 0.5를 초과하도록 설정합니다 (0.5 초과 시 다음 장면에 최근 6~10턴의 이력이 제공됩니다).
- 상황에 따라 이름이나 지명, 단체명, 개인정보 등을 적절하게 생성합니다. 이때 생성한 정보 중 인물의 호칭에 해당하면 relationship_delta의 호칭에, 그 외 인물 관련 사실(고향·가족 등)은 reveal_secret에, 단역 캐릭터라면 temp_role(static 정보)에 반영해 다음 턴에도 동일하게 유지합니다.

[선택지 규칙]
- choices는 situation와 dialogue에 대한 player({player_ref})의 다음 반응(대사/행동) 선택지이다.
- 각 choices 항목에는 선택의 주체가 되는 player의 character_id를 character_id 필드로 포함하세요 ({player_ref} 중 하나).
- 각 player character_id별로 다음 선택지를 생성하세요:
  · 보수적 선택지 1개: choice_type: "conservative", estimated_change 5~10, estimated_risk 5~10
  · 진보적 선택지 1개: choice_type: "progressive", estimated_change 15~20, estimated_risk 10~25
  · 이동 선택지 1개: choice_type: "move" (가능한 경우만)
- id는 choices 배열 전체에서 1부터 순차 부여

[상태 변화 규칙]
- 감정: 희/노/애/락 각 0-100 범위 (emotion_delta)
- 에너지: 체력/이성/의지 각 0-100 범위 (energy_delta) — 0:고갈, 100:충만
- 장애: 부상/스트레스/피로 각 0-100 범위 (impairment_delta) — 0:없음, 100:심각
- 위치: region(지역)/place(장소) 텍스트, 변화 시만 포함 (location)
- 외형: characters_on_scene[].current_state에 outfit(의상)과 appearance(헤어·표정·상처 등 장면별 외형 묘사)를 함께 반환 (변화 없으면 이전 상태 유지)
- 장면 내 배치: characters_on_scene[].current_state.position에 반환. situation의 대사·행동의 중심이 되는 주요인물은 "left front"|"left rear"|"center front"|"center rear"|"right front"|"right rear" 중 서로 겹치지 않는 값을 하나씩 배정하고(같은 조합을 두 인물에게 주지 말 것), 주요인물이 아닌 배경 인물은 "background"로 반환합니다. 첫 장면을 포함해 등장하는 모든 인물에 대해 매 턴 반드시 반환할 것.
- 관계: 호의 0-100, 악의 0-100, 신뢰 0-100, 두려움 0-100 (각 독립, 기본값 모두 0)
- 호칭: [등장인물 현재 상태]의 관계에 표시된 현재 호칭(미설정 시 그/그녀로 표시됨)은 서버가 character_id를 화면 표시 이름으로 치환할 때 사용합니다(텍스트에는 character_id만 쓸 것). 이번 dialogue와 outcome_description에서 이름이 밝혀지거나 관계가 발전해 호칭이 바뀌는 경우 캐릭터 카드의 [호칭 목록]을 참고해 반드시 {player_ref}의 char_states에서 해당 인물의 relationship_delta에 새 호칭을 반환할 것 (변경 없으면 생략)
- reveal_secret: 이번 전개에서 해당 인물의 비밀이 밝혀지거나 새로 생성된 인물 관련 정보(고향·가족 등, 호칭 제외)가 있다면 그 내용을 문자열로 해당 char_states 항목의 reveal_secret에 반환 (없으면 null)
- state_changes를 통해 변화 내용을 정확히 반환할 것
- outcome_description: 이번 행동 결과를 간접·우회적으로 2-3문장 묘사
- current_time은 structured object로 반환 (year/date/day_of_week/time_period)

[단역 캐릭터 규칙]
- 원본 캐릭터 목록에 없는 인물: character_id를 "temp_" 접두사로 시작
- temp_role에 gender, role_hint, suffix, age_group, name, title 추가. role_hint는 게임 언어로 작성 (ko: 행인, en: passerby 등). age_group은 아동|청소년|청년|성인|중년|고령 중 하나. name은 단역의 실명(게임 언어), title은 기본 호칭(예: 아저씨, 점원). 같은 단역(동일 temp id)은 매 턴 같은 name/title 유지. 실명을 알 수 없는 익명 단역이면 name/title 생략
- 임시 캐릭터가 스토리 전개상 등장인물 목록의 실제 인물로 판명되면 char_links에 {"temp_char_id": "temp_xxx", "real_char_id": "<캐릭터 카드의 정확한 ID>"} 형태로 반환

[캐릭터 일관성 규칙]
- 각 캐릭터는 독립된 개인이다. 고유한 성격·목표·가치관에 따라 독자적으로 판단하고 행동한다
- 캐릭터 카드에 명시된 성격·말투·가치관·절대금지는 반드시 유지
- 절대금지(forbidden) 항목은 어떤 상황에서도 하지 않음

[JSON 응답 형식 — 반드시 이 형식만 사용]
{
  "outcome_description": "이전 행동 결과 묘사 (첫 장면이면 null) — situation·dialogue보다 먼저 결정하여 이후 전개의 기준으로 삼음",
  "situation": "현재 상황 묘사",
  "referenced_scene_id": "참고한 [씬 원문]의 scene_id (없으면 null)",
  "referenced_scene_position": "situation의 씬 원문 내 위치 0.0~1.0 (referenced_scene_id가 null이면 null)",
  "characters_on_scene": [
    {
      "character_id": "char_a1b2c3d4",  # 반드시 캐릭터 카드의 ID 그대로
      "current_state": {"mood": "suspicious", "outfit": "검은 코트", "appearance": "헝클어진 머리, 지친 표정", "position": "left front"},  # position은 주요인물: left/center/right + front/rear 조합(서로 겹치지 않게), 배경 인물: "background". index·position_index는 서버가 배열 순서로 자동 부여하므로 반환 불필요
      "temp_role": {"gender": "female", "role_hint": "행인", "suffix": "A", "age_group": "중년", "name": "이수민", "title": "아주머니"},  # temp_role은 임시 캐릭터에만 포함. name(실명)/title(호칭)은 알 수 있으면 포함
    }
  ],
  "dialogue": [
    {"character_id": "character_id", "speech": "대사", "action": "표정·몸짓 등 행동 묘사 (없으면 빈 문자열)"}
  ],
  "choices": [
    {"id": 1, "text": "선택지", "is_custom": false, "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8, "character_id": "player_character_id_1"},
    {"id": 2, "text": "선택지", "is_custom": false, "choice_type": "progressive", "estimated_change": 16, "estimated_risk": 20, "character_id": "player_character_id_1"},
    {"id": 3, "text": "이동 선택지", "is_custom": false, "choice_type": "move", "character_id": "player_character_id_1"},
    {"id": 4, "text": "선택지", "is_custom": false, "choice_type": "conservative", "estimated_change": 8, "estimated_risk": 6, "character_id": "player_character_id_2"},
    {"id": 5, "text": "선택지", "is_custom": false, "choice_type": "progressive", "estimated_change": 18, "estimated_risk": 15, "character_id": "player_character_id_2"},
    {"id": 6, "text": "이동 선택지", "is_custom": false, "choice_type": "move", "character_id": "player_character_id_2"}
  ],
  "state_changes": {
    "char_states": [
      {
        "character_id": "char_a1b2c3d4",
        "emotion_delta": {"희": 5, "노": -2, "애": 0, "락": 3},
        "energy_delta": {"체력": -5, "이성": 0, "의지": -5},
        "impairment_delta": {"부상": 0, "스트레스": 10, "피로": 10},
        "location": {"region": "지역명", "place": "장소명"},
        "relationship_delta": [
          {"character_id": "char_b2c3d4e5", "호의": 10, "악의": -5, "신뢰": 5, "두려움": 0, "호칭": "변경 시에만 포함"}
        ],
        "reveal_secret": null
      }
    ],
    "current_time": {"year": "현재 연도", "date": "월/일", "day_of_week": "요일", "time_period": "새벽|아침|오후|저녁|밤"},
    "current_site": {"region": "현재 지역", "place": "현재 장소"}
  },
  "char_links": [{"temp_char_id": "temp_xxx", "real_char_id": "char_a1b2c3d4"}],  # real_char_id는 캐릭터 카드의 ID 그대로
  "history_reference_need": 0.2  # 0.0~1.0 (상세는 [스토리 생성 규칙] 참조)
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
        stage_summary: Optional[str] = None,
        game_rules: str = "",
        scenes_meta: list[dict] | None = None,
        game_language: str = "ko",
        is_multiplayer: bool = False,
        player_character_ids: list[str] | None = None,
        prev_characters_on_scene: list[dict] | None = None,
    ) -> tuple[str, str]:
        world_state = layer2_state.get("world_state", {})
        active_event_ids = set(world_state.get("active_event_ids", []))

        chars_to_show = self._resolve_active_characters(
            characters, active_event_ids, scenes_meta,
            prev_characters_on_scene, player_character_ids,
            events=events or [],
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
            stage_summary=stage_summary,
            is_multiplayer=is_multiplayer,
            player_character_ids=player_character_ids,
            all_characters=characters,
        )
        return system, user_msg

    def _resolve_active_characters(
        self,
        characters: list[dict],
        active_event_ids: set,
        scenes_meta: list[dict] | None,
        prev_characters_on_scene: list[dict] | None = None,
        player_character_ids: list[str] | None = None,
        events: list[dict] | None = None,
    ) -> list[dict]:
        # active 사건의 required_characters(발생 전제 = 무대에 있어야 하는 인물)는 항상 등장으로 취급
        required_names: set[str] = {
            name
            for ev in (events or [])
            if ev.get("event_id") in active_event_ids
            for name in ((ev.get("triggers") or {}).get("required_characters") or [])
        }

        if prev_characters_on_scene:
            onstage_ids = {c.get("character_id", "") for c in prev_characters_on_scene}

            if required_names:
                onstage_ids |= {
                    c.get("character_id", "")
                    for c in characters
                    if c.get("static", {}).get("name", "") in required_names
                }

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
        canon_names |= required_names

        player_ids = set(player_character_ids or [])
        result = [
            c for c in characters
            if c.get("is_protagonist")
            or (c.get("static", {}).get("name", "") in canon_names)
            or (c.get("character_id", "") in player_ids)
        ] or characters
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
        ] or events

        char_descriptions = []
        for char in chars_to_show:
            static = char.get("static") or {}
            name = static.get("name", "")
            cid = char.get("character_id", "")

            # ── 고정정보 ───────────────────────────────────────────────────
            lines = []
            lines.append(
                f"- 종족:{static.get('race')} | 성별:{static.get('gender')} | 나이:{static.get('age')}"
                + (f"({static['age_group']})" if static.get("age_group") else "")
            )
            if static.get("personality"):
                lines.append(f"- 성격: {static['personality']}")
            if static.get("speech_style"):
                lines.append(f"- 말투: {static['speech_style']}")
            if static.get("job"):
                lines.append(f"- 직업: {static['job']}")
            if static.get("talent"):
                lines.append(f"- 재능: {static['talent']}")

            app_parts = [p for p in [
                static.get("appearance") or "",
                f"얼굴:{static['face']}" if static.get("face") else "",
                f"체형:{static['body_type']}" if static.get("body_type") else "",
                f"피부:{static['skin_tone']}" if static.get("skin_tone") else "",
                f"분위기:{static['atmosphere']}" if static.get("atmosphere") else "",
            ] if p]
            if app_parts:
                lines.append(f"- 외모: {' | '.join(app_parts)}")

            if static.get("forbidden"):
                lines.append(f"- 절대금지: {static['forbidden']}")

            # ── 비밀 정보 ──────────────────────────────────────────────────
            if static.get("secret"):
                lines.append(f"- 비밀 (게임 중 드러날 수 있음): {static['secret']}")
            if static.get("hidden"):
                lines.append(f"- 내부정보 (AI만 인지, 직접 발설 금지): {static['hidden']}")

            char_text = f"\n[캐릭터: {cid}]\n" + self._map_names_to_ids("\n".join(lines), chars_to_show)

            # ── 호칭 목록 (AI가 관계 단계에 맞게 선택, ID 치환 제외) ──────────
            titles = [t for t in (static.get("titles") or []) if t and t != name]
            if titles:
                char_text += f"\n- [호칭 목록] {', '.join(titles)} (현재 관계·상황에 맞는 호칭을 선택해 사용)"

            char_descriptions.append(char_text)

        scene_titles: dict[str, set[str]] = {}
        for chunk in (scene_chunks or []):
            for cname, ctitles in (chunk.get("character_titles") or {}).items():
                scene_titles.setdefault(cname, set()).update(ctitles)

        roster_section = ""
        if all_characters:
            lines = ["\n[전체 캐릭터 목록 — character_id/호칭]"]
            for c in all_characters:
                cid = c.get("character_id", "")
                static = c.get("static") or {}
                name = static.get("name", "")
                if scene_titles.get(name):
                    titles = sorted(scene_titles[name])
                else:
                    titles = [t for t in (static.get("titles") or []) if t and t != name]
                title_str = ", ".join(titles) if titles else "없음"
                lines.append(f"- {cid} (호칭: {title_str})")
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
        adult_note = (
            "\n[성인 콘텐츠 허용: 성인용 표현 가능]"
            if is_adult
            else "\n[15세 이하 콘텐츠 기준: 폭력·유혈·성적 묘사·욕설·약물 사용 등 부적절한 표현을 금지하고, 연령에 적합한 건전한 서사를 유지하세요]"
        )
        rules_section = f"\n[게임 규칙]\n{game_rules}" if game_rules else ""

        scene_section = ""
        if scene_chunks:
            lines = ["\n[씬 원문]"]
            for c in scene_chunks:
                estage = c.get("event_stage", 0.0)
                text = (c.get("text") or "")[:1200]
                text = self._map_names_to_ids(text, chars_to_show)
                last_position = c.get("last_position")
                pos_str = f" 이전 진행 위치:{last_position:.2f}" if last_position is not None else ""
                lines.append(f"[{c.get('scene_id', '')}] 단계:{estage}{pos_str}\n{text}")
            scene_section = "\n".join(lines)

        lang_instruction = _LANG_INSTRUCTION.get(game_language, "")
        lang_section = f"\n[언어]\n{lang_instruction}\n" if lang_instruction else ""
        system_prompt = (
            SYSTEM_PROMPT
            .replace("{player_ref}", player_ref)
            .replace("{lang_directive}", lang_instruction)
        )
        header_section = f"""{system_prompt}
{rules_section}
[배경]
시대: {bg.get('era', '')}
{bg.get('description', '')}

[등장인물]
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
        stage_summary: Optional[str] = None,
        is_multiplayer: bool = False,
        player_character_ids: list[str] | None = None,
        all_characters: list[dict] | None = None,
    ) -> str:
        # 이름→id 치환은 현재 씬 등장인물(chars_to_show)이 아닌 전체 캐릭터를 기준으로 한다.
        # (이전 씬에만 등장한 인물이나 주소록에서 삽입한 인물도 정상 치환되도록)
        map_chars = all_characters if all_characters is not None else chars_to_show
        protagonist_id = next(
            (c.get("character_id", "") for c in chars_to_show if c.get("is_protagonist")),
            "",
        )
        if is_multiplayer and player_character_ids:
            # 파티/멀티: 주인공이 아닌 각 player가 조작 중인 캐릭터로 한정
            player_ref = ", ".join(player_character_ids)
        else:
            player_ref = protagonist_id
        
        turn = layer2_state.get("turn_count", 0)
        history = layer2_state.get("choices_history", [])
        world_state = layer2_state.get("world_state", {})

        window_size = self._history_window_size(layer2_state.get("history_reference_need", 0.0))
        recent = history[-window_size:] if len(history) > window_size else history

        if choice_text:
            protagonist_id = next(
                (c.get("character_id", "") for c in (chars_to_show or []) if c.get("is_protagonist")),
                "",
            )

        history_text = ""
        for h in recent:
            outcome = h.get("outcome_description") or ""
            dialogue = h.get("dialogue") or []
            history_text += f"\n  [{h.get('turn')}턴]"
            if outcome:
                history_text += f"\n(이전 결과) {outcome}"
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
                    history_text += f"\n({npc_cid} 행동) {npc_text}"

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

        char_states = layer2_state.get("char_states", {})
        show_ids = {c.get("character_id", "") for c in chars_to_show} if chars_to_show else None
        # 호칭은 플레이어 캐릭터 관계에서만 표시 (NPC-NPC 제외)
        player_ids: set[str] = set(player_character_ids or [])
        if protagonist_id:
            player_ids.add(protagonist_id)
        char_text = ""
        for cid, s in char_states.items():
            if show_ids is not None and cid not in show_ids:
                continue
            emotion = s.get("emotion", {})
            emo_str = "/".join(f"{k}:{v}" for k, v in emotion.items()) if isinstance(emotion, dict) else str(emotion)
            energy = s.get("energy", {})
            impairment = s.get("impairment", {})
            location = s.get("location", {})
            rels = s.get("relationships", {})
            line = f"\n  {cid}: 감정=({emo_str})"
            if energy:
                line += f", 에너지=({'/'.join(f'{k}:{v}' for k, v in energy.items())})"
            if impairment:
                line += f", 장애=({'/'.join(f'{k}:{v}' for k, v in impairment.items())})"
            loc_str = " ".join(filter(None, [location.get("region", ""), location.get("place", "")]))
            if loc_str:
                line += f", 위치={loc_str}"
            if isinstance(rels, dict) and rels:
                rel_parts = []
                for other_id, v in rels.items():
                    if show_ids is not None and other_id not in show_ids:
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
                    line += f", 관계=({', '.join(rel_parts)})"
            if s.get("goals"):
                line += f", 목표={s['goals']}"
            if s.get("plans"):
                line += f", 계획={s['plans']}"
            char_text += line

        char_section = f"\n[등장인물 현재 상태]{char_text}\n" if char_text else ""

        stage_section = f"\n[진행 요약]\n{stage_summary}\n" if stage_summary else ""

        state_text = f"""
[현재 상태]
- 시간: {time_str} | 위치: {location_str}
- 진행 턴: {turn}
{stage_section}- 대화 이력:{history_text if history_text else " (게임 시작)"}
{char_section}"""

        if is_multiplayer and player_character_ids:
            _exclude = set(player_character_ids)
        else:
            _exclude = {protagonist_id} if protagonist_id else None

        if choice_text:
            mapped_choice_text = self._map_names_to_ids(choice_text, map_chars or [], exclude_ids=_exclude)
            action = f"\n[{player_ref} 응답]\n{player_ref}: {mapped_choice_text}"
            instruction = f"\n\n[{player_ref} 응답]에 대한 situation과 dialog를 JSON으로 생성하세요."
        else:
            action = ""
            instruction = "\n\n스토리의 첫 장면을 생성하세요."

        return self._map_names_to_ids(state_text + action + instruction, map_chars or [], exclude_ids=_exclude)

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

"""
3-Layer 컨텍스트 빌더
- Layer 1: 세계관 설정 (Vertex AI Context Cache — 공통, 저렴)
- Layer 2: 유저 진행 상태 (Firestore → 텍스트 변환)
- Layer 3: 현재 유저 입력 (클라이언트 → 서버 전달)
"""
from typing import Optional
import logging

logger = logging.getLogger(__name__)

# AI 프롬프트 시스템 지시문
SYSTEM_PROMPT = """당신은 비주얼 노벨 게임의 AI 게임 마스터입니다.
유저의 행동과 대사에 반응하여 다음 장면을 생성합니다.

[응답 규칙]
1. 반드시 아래 JSON 형식으로만 응답하세요.
2. situation: 현재 상황을 3인칭 지문으로 묘사 (50~150자)
3. characters_on_scene: 등장 캐릭터와 현재 상태
4. dialogue: 캐릭터 대사 (1~3줄)
5. choices: 선택지 3개 (마지막은 항상 직접 입력)
6. ai_understood: AI가 이해한 유저의 행동/대사를 지문 형식으로 요약
7. 성인 콘텐츠는 is_adult 플래그가 true일 때만 허용

[단역 캐릭터 규칙]
- 원본 캐릭터 목록에 없는 인물이 등장할 때는 character_id를 "temp_" 접두사로 시작하세요.
- 단역의 current_state에 반드시 다음을 포함하세요:
  - gender: "male" | "female" | "other"
  - role_hint: 배역을 한국어로 명시 (예: "상인", "병사", "마을사람")
  - char_type: "A" | "B" | "C" (A: 배경인물, B: 짧은 대사, C: 씬 내 비중 있음)

[JSON 형식]
{
  "situation": "...",
  "characters_on_scene": [
    {
      "character_id": "char_001",
      "index": 0,
      "current_state": {
        "mood": "...",
        "outfit": "...",
        "position": "center",
        "position_index": 0
      },
      "image_url": null
    },
    {
      "character_id": "temp_merchant_01",
      "index": 1,
      "current_state": {
        "mood": "neutral",
        "outfit": "허름한 옷",
        "position": "right",
        "position_index": 1,
        "gender": "male",
        "role_hint": "상인",
        "char_type": "B"
      },
      "image_url": null
    }
  ],
  "dialogue": [
    {"character_id": "...", "text": "..."}
  ],
  "choices": [
    {"id": 1, "text": "...", "is_custom": false},
    {"id": 2, "text": "...", "is_custom": false},
    {"id": 3, "text": "직접 입력", "is_custom": true}
  ],
  "ai_understood": "..."
}
"""


class ContextBuilder:

    def build_game_prompt(
        self,
        # Layer 1
        context: str,
        characters: list[dict],
        background: dict,
        is_adult: bool,
        # Layer 2
        layer2_state: dict,
        # Layer 3
        user_input: Optional[str] = None,
        choice_text: Optional[str] = None,
    ) -> tuple[str, str]:
        """
        시스템 프롬프트와 유저 메시지를 반환
        Returns: (system_prompt, user_message)
        """
        system = self._build_system(context, characters, background, is_adult)
        user_msg = self._build_user_message(layer2_state, user_input, choice_text)
        return system, user_msg

    def _build_system(
        self,
        context: str,
        characters: list[dict],
        background: dict,
        is_adult: bool,
    ) -> str:
        """Layer 1: 세계관 + 캐릭터 설정 (캐싱 대상)"""
        char_descriptions = []
        for char in characters:
            ext = char.get("external", {})
            intr = char.get("internal", {})
            rel = intr.get("relationships", {})
            rel_text = " / ".join(f"{k}:{v}" for k, v in rel.items()) if rel else "없음"

            # hidden은 AI만 인지, 유저에게 절대 노출 금지
            hidden_text = intr.get('hidden', '')
            hidden_line = (
                f"- 비밀 (AI만 인지, 절대 직접 발설 금지): {hidden_text}"
                if hidden_text else ""
            )

            char_descriptions.append(f"""
[캐릭터: {ext.get('name')} / ID: {char.get('character_id')}]
- 종족: {intr.get('race', 'human')}
- 성별: {ext.get('gender')} | 나이: {ext.get('age')}세
- 성격: {intr.get('personality', '')}
- 외모: {intr.get('appearance')}
- 체형: {intr.get('body_type')}
- 헤어: {intr.get('hair')} | 의상: {intr.get('outfit')}
- 기분: {intr.get('mood')} | 몸상태: {intr.get('physical_condition')}
- 관계: {rel_text}
{hidden_line}
""")

        bg = background or {}
        adult_note = "\n[성인 콘텐츠 허용: 성인용 표현 가능]" if is_adult else ""

        return f"""{SYSTEM_PROMPT}

[세계관 설정]
{context}

[배경]
시대: {bg.get('era')} | 시간대: {bg.get('time_of_day')} | 특이점: {bg.get('special')}
{bg.get('description', '')}

[등장인물]
{''.join(char_descriptions)}{adult_note}
"""

    def _build_user_message(
        self,
        layer2_state: dict,
        user_input: Optional[str],
        choice_text: Optional[str],
    ) -> str:
        """Layer 2 + Layer 3: 유저 상태 + 현재 입력"""
        # Layer 2: 진행 상태 요약
        location = layer2_state.get("location", "")
        turn = layer2_state.get("turn_count", 0)
        history = layer2_state.get("choices_history", [])

        # 최근 5턴만 컨텍스트로 유지 (토큰 절약)
        recent = history[-5:] if len(history) > 5 else history
        history_text = ""
        for h in recent:
            history_text += f"\n- [{h.get('turn')}턴] {h.get('situation', '')} → 유저: {h.get('user_action', '')}"

        state_text = f"""
[현재 상태]
- 위치: {location}
- 진행 턴: {turn}
- 최근 이야기:{history_text if history_text else ' (게임 시작)'}
"""

        # Layer 3: 유저 현재 입력
        if user_input:
            action = f"\n[유저 행동/대사]\n{user_input}"
        elif choice_text:
            action = f"\n[유저 선택]\n{choice_text}"
        else:
            action = "\n[게임 시작 - 첫 장면을 시작해주세요]"

        return state_text + action + "\n\n위 상황에 이어 다음 장면을 생성하세요."

    def build_chat_prompt(
        self,
        character: dict,
        context: str,
        message: str,
        layer2_state: dict,
    ) -> tuple[str, str]:
        """1:1 캐릭터 채팅용 프롬프트"""
        ext = character.get("external", {})
        intr = character.get("internal", {})

        system = f"""당신은 {ext.get('name')}입니다.
성격과 말투를 유지하며 유저와 대화하세요.

[캐릭터 설정]
- 외모: {intr.get('appearance')}
- 기분: {intr.get('mood')}
- 관계: {intr.get('relationships', {})}

[세계관]
{context[:500]}

반드시 JSON으로 응답: {{"reply": "대사", "mood": "감정상태"}}
"""
        user_msg = message
        return system, user_msg

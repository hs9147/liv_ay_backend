"""
에피소드 생성 서비스

AI 1회 호출로 에피소드 텍스트 + 사건 + 신규 인물 + 관계를 동시 생성.
"""
import logging
import re
from typing import Optional

from pydantic import BaseModel

from app.core.config import get_settings
from app.services.scene_event_extract_service import (
    _call_ai,
    _parse_json,
)

logger = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r'[.。!！?？…」』""\n]\s*')


def split_episode_into_chunks(text: str, n: int = 5) -> list[tuple[int, str]]:
    """텍스트를 n등분하되 문장 경계에서 분할. 반환: [(offset_within_text, chunk_text), ...]"""
    if not text or n <= 0:
        return []
    if n == 1:
        return [(0, text)]

    target_size = len(text) / n
    chunks: list[tuple[int, str]] = []
    start = 0

    for i in range(n - 1):
        ideal = int(target_size * (i + 1))
        best = ideal
        # ideal 위치 이후에서 가장 가까운 문장 끝 탐색
        m = _SENTENCE_END.search(text, ideal)
        if m and m.end() - ideal < target_size * 0.4:
            best = m.end()
        else:
            # 이전 방향으로 탐색
            for match in _SENTENCE_END.finditer(text, max(start, ideal - int(target_size * 0.4)), ideal):
                best = match.end()
        if best <= start:
            best = ideal
        chunks.append((start, text[start:best]))
        start = best

    chunks.append((start, text[start:]))
    return [(off, chunk) for off, chunk in chunks if chunk]


def _episode_model() -> str | None:
    s = get_settings()
    return s.ai_model_episode or s.vertex_ai_model


# ── 구조화 출력 스키마 ──────────────────────────────────────────

class _CharStatic(BaseModel):
    gender: str = ""
    age: str = ""
    personality: str = ""
    job: str = ""
    appearance: str = ""
    speech_style: str = ""

class _CharBehavioral(BaseModel):
    background: str = ""
    values: str = ""
    abilities: str = ""

class _NewCharacter(BaseModel):
    name: str
    static: Optional[_CharStatic] = None
    behavioral: Optional[_CharBehavioral] = None
    is_protagonist: bool = False

class _Event(BaseModel):
    name: str = ""
    summary: str = ""
    required_characters: list[str] = []
    stage_range: list[str] = []

class _Relationship(BaseModel):
    char_a: str
    char_b: str
    affection: int = 0
    hostility: int = 0
    trust: int = 0
    fear: int = 0

class EpisodeResponseSchema(BaseModel):
    episode_text: str
    event: Optional[_Event] = None
    new_characters: list[_NewCharacter] = []
    relationships: list[_Relationship] = []


EPISODE_GEN_SYSTEM = """당신은 인터랙티브 소설의 에피소드 작가입니다.

규칙:
- 주어진 시놉시스와 배경 설정을 바탕으로 에피소드를 작성합니다.
- 에피소드는 1500~3000자(한국어 기준) 분량의 서사적 장면으로, 캐릭터의 대사와 행동을 포함합니다.
- 이전 에피소드의 인물과 사건을 자연스럽게 이어갑니다.
- 사용자 방향이 주어지면 해당 방향으로 스토리를 전개합니다.
- 에피소드 끝에 다음 화로 이어질 수 있는 여운을 남깁니다.
- 에피소드에서 발생한 핵심 사건 1개를 추출합니다.
- 기존 인물 목록에 없는 신규 인물이 등장하면 정보를 포함합니다 (기존 인물은 제외).
- 신규 인물과 기존 인물 간 관계가 있으면 초기 관계값(-100~100)을 설정합니다 (0은 생략)."""


class EpisodeGenService:

    async def generate_episode(
        self,
        synopsis: str,
        era: str,
        background_description: str,
        episode_number: int,
        characters: list[dict],
        previous_events: list[dict],
        user_direction: str,
        source_language: str,
        recent_context: str = "",
        existing_character_names: list[str] | None = None,
        is_adult: bool = False,
    ) -> dict:
        parts = []
        if not recent_context and synopsis:
            parts.append(f"시놉시스: {synopsis}")
        parts.append(f"시대/배경: {era}")
        if is_adult:
            parts.append("등급: 성인물 (성인 대상 표현 허용)")
        if background_description:
            parts.append(f"배경 설명: {background_description}")

        if characters:
            char_lines = []
            for c in characters:
                s = c.get("static") or {}
                b = c.get("behavioral") or {}
                name = s.get("name") or c.get("name", "")
                if not name:
                    continue
                fields = {k: v for k, v in s.items() if v and k != "name"}
                fields.update({k: v for k, v in b.items() if v})
                if fields:
                    detail = ", ".join(f"{k}={v}" for k, v in fields.items())
                    char_lines.append(f"- {name}: {detail}")
                else:
                    char_lines.append(f"- {name}")
            if char_lines:
                parts.append("등장인물:\n" + "\n".join(char_lines))

        if existing_character_names:
            parts.append(f"[기존 인물 목록]: {', '.join(existing_character_names)}")

        if recent_context:
            parts.append(f"최근 스토리:\n{recent_context}")

        if previous_events:
            event_lines = []
            for ev in previous_events:
                name = ev.get("name", "")
                desc = ev.get("description", "")
                event_lines.append(f"- {name}: {desc}" if desc else f"- {name}")
            parts.append("이전 사건:\n" + "\n".join(event_lines))

        if user_direction:
            parts.append(f"사용자 방향: {user_direction}")

        parts.append(f"{episode_number}번째 에피소드를 1500~3000자 분량으로 작성하세요.")
        if source_language != "ko":
            lang_map = {"en": "영어", "ja": "일본어", "zh": "중국어"}
            parts.append(f"작성 언어: {lang_map.get(source_language, source_language)}")

        user_msg = "\n\n".join(parts)
        raw = await _call_ai(
            EPISODE_GEN_SYSTEM, user_msg,
            max_tokens=8192,
            model=_episode_model(),
            response_schema=EpisodeResponseSchema,
        )
        data = _parse_json(raw)
        if not data.get("episode_text"):
            data["episode_text"] = raw.strip()
        return data

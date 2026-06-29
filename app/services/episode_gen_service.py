"""
에피소드 생성 서비스

1. AI로 에피소드 텍스트 생성 (시놉시스/시대/인물/이전사건/사용자방향 기반)
2. 생성된 텍스트에서 경량 단일 사건 추출 (Phase 2 요약 + Phase 3 종합, Phase 4 생략)
"""
import asyncio
import logging

from app.core.config import get_settings
from app.services.scene_event_extract_service import (
    _split_into_scenes,
    _call_ai,
    _parse_json,
    SCENE_SUMMARY_SYSTEM,
    EVENT_FINALIZE_SYSTEM,
    MAX_PARALLEL,
)

logger = logging.getLogger(__name__)


def _episode_model() -> str | None:
    s = get_settings()
    return s.ai_model_episode or s.vertex_ai_model

_INFO_BUDGET = 4000

EPISODE_GEN_SYSTEM = """당신은 인터랙티브 소설의 에피소드 작가입니다.

규칙:
- 주어진 시놉시스와 배경 설정을 바탕으로 에피소드를 작성합니다.
- 에피소드는 1000~2000자 분량의 서사적 장면으로, 캐릭터의 대사와 행동을 포함합니다.
- 이전 에피소드의 인물과 사건을 자연스럽게 이어갑니다.
- 사용자 방향이 주어지면 해당 방향으로 스토리를 전개합니다.
- 에피소드 끝에 다음 화로 이어질 수 있는 여운을 남깁니다.
- 반드시 JSON만 반환합니다.

JSON Schema:
{"episode_text": string}"""


class EpisodeGenService:

    @staticmethod
    def _build_characters_text(characters: list[dict]) -> str:
        lines = []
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
                lines.append(f"- {name}: {detail}")
            else:
                lines.append(f"- {name}")
        return "\n".join(lines)

    @staticmethod
    def _build_events_text(events: list[dict]) -> str:
        lines = []
        for ev in events:
            name = ev.get("name", "")
            desc = ev.get("description", "")
            lines.append(f"- {name}: {desc}" if desc else f"- {name}")
        return "\n".join(lines)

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
    ) -> str:
        parts = [
            f"시놉시스: {synopsis}",
            f"시대/배경: {era}",
        ]
        if background_description:
            parts.append(f"배경 설명: {background_description}")

        char_text = self._build_characters_text(characters)
        event_text = self._build_events_text(previous_events)
        info_used = len(char_text) + len(event_text)
        if info_used > _INFO_BUDGET:
            char_budget = min(len(char_text), _INFO_BUDGET * 3 // 4)
            event_budget = _INFO_BUDGET - char_budget
            if char_text:
                char_text = char_text[:char_budget]
            if event_text:
                event_text = event_text[:event_budget]

        if char_text:
            parts.append(f"등장인물:\n{char_text}")
        if recent_context:
            parts.append(f"최근 스토리:\n{recent_context}")
        if event_text:
            parts.append(f"이전 사건:\n{event_text}")
        if user_direction:
            parts.append(f"사용자 방향: {user_direction}")

        parts.append(f"{episode_number}번째 에피소드를 1000~2000자 분량으로 작성하세요.")
        if source_language != "ko":
            lang_map = {"en": "영어", "ja": "일본어", "zh": "중국어"}
            parts.append(f"작성 언어: {lang_map.get(source_language, source_language)}")

        user_msg = "\n\n".join(parts)
        raw = await _call_ai(EPISODE_GEN_SYSTEM, user_msg, max_tokens=4096, model=_episode_model())
        data = _parse_json(raw)
        text = data.get("episode_text", "")
        if not text:
            text = raw.strip()
        return text

    async def extract_single_event(
        self,
        episode_text: str,
        episode_number: int,
        existing_character_names: list[str],
        source_language: str,
    ) -> tuple[dict, list[dict]]:
        scenes = _split_into_scenes(episode_text)
        if not scenes:
            return {}, []

        sem = asyncio.Semaphore(MAX_PARALLEL)

        async def _summarize(scene: dict) -> dict:
            async with sem:
                raw = await _call_ai(SCENE_SUMMARY_SYSTEM, scene["text"], max_tokens=2048, model=_episode_model())
                return _parse_json(raw)

        summaries = await asyncio.gather(*[_summarize(s) for s in scenes])

        scene_ids = []
        scene_summaries = []
        all_characters = []
        all_char_static: dict[str, dict] = {}
        all_char_behavioral: dict[str, dict] = {}

        for i, (scene, summary_data) in enumerate(zip(scenes, summaries)):
            sid = f"ep{episode_number:03d}_s{i:03d}"
            scene_ids.append(sid)
            scene_summaries.append(summary_data.get("summary", ""))

            for c in summary_data.get("characters", []):
                name = c.get("full_name") or c.get("given_name") or (c.get("alias") or [""])[0] or c.get("surname", "")
                if name and name not in all_characters:
                    all_characters.append(name)

            for name, info in summary_data.get("character_static", {}).items():
                if name not in all_char_static:
                    all_char_static[name] = info
                else:
                    for k, v in info.items():
                        if v and not all_char_static[name].get(k):
                            all_char_static[name][k] = v

            for name, info in summary_data.get("character_behavioral", {}).items():
                if name not in all_char_behavioral:
                    all_char_behavioral[name] = info
                else:
                    for k, v in info.items():
                        if v and not all_char_behavioral[name].get(k):
                            all_char_behavioral[name][k] = v

        combined_summary = "\n".join(
            f"[{sid}] {s}" for sid, s in zip(scene_ids, scene_summaries)
        )

        existing_names_str = ""
        if existing_character_names:
            existing_names_str = f"\n[기존 실명 목록]: {', '.join(existing_character_names)}"

        finalize_user = f"[에피소드 {episode_number} 씬 요약]{existing_names_str}\n\n{combined_summary}"
        raw = await _call_ai(EVENT_FINALIZE_SYSTEM, finalize_user, max_tokens=2048, model=_episode_model())
        event_data = _parse_json(raw)

        event_id = f"ev_ep{episode_number:03d}"
        event = {
            "event_id": event_id,
            "name": event_data.get("name", f"에피소드 {episode_number} 사건"),
            "summary": event_data.get("summary", ""),
            "priority": 1,
            "scene_ids": scene_ids,
            "stage_range": event_data.get("stage_range", ["도입", "전개"]),
            "scene_stages": event_data.get("scene_stages", {}),
            "first_occurrence_condition": event_data.get("first_occurrence_condition", {}),
            "required_characters": event_data.get("required_characters", []),
            "forbidden_characters": event_data.get("forbidden_characters", []),
            "character_locations": event_data.get("character_locations", []),
            "character_states": event_data.get("character_states", []),
            "character_relations": event_data.get("character_relations", []),
            "world_state": event_data.get("world_state", {}),
        }

        characters_out = []
        char_groups = event_data.get("character_groups", [])
        known_canonicals = set()
        for g in char_groups:
            canonical = g.get("canonical", "")
            if not canonical or canonical in known_canonicals:
                continue
            known_canonicals.add(canonical)
            characters_out.append({
                "name": canonical,
                "titles": [r for r in g.get("refs", []) if r != canonical],
                "static": all_char_static.get(canonical, {}),
                "behavioral": all_char_behavioral.get(canonical, {}),
                "is_protagonist": False,
            })

        return event, characters_out

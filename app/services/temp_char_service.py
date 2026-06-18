"""
임시 캐릭터 서비스
- AI가 생성한 장면에서 원본 컨텐츠에 없는 단역 감지
- canonical_id 부여 및 character_id 치환
"""
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

_VALID_TEMP_GENDERS = {"male", "female", "unknown"}
_VALID_TEMP_TYPES = {"A", "B", "C"}
_VALID_TEMP_AGE_GROUPS = {"아동", "청소년", "청년", "성인", "중년", "고령"}
_DEFAULT_AGE_GROUP = "성인"


class TempCharService:

    def __init__(self):
        pass

    # ── 단역 감지 및 canonical_id 부여 ───────────────────
    def resolve_scene_characters(
        self,
        scene_data: dict,
        content_character_ids: list[str],
    ) -> dict:
        chars_on_scene = scene_data.get("characters_on_scene", [])
        resolved = []
        id_map: dict[str, str] = {}

        for char in chars_on_scene:
            char_id = char.get("character_id", "")

            if char_id in content_character_ids:
                resolved.append(char)
                continue

            role_hint, gender, char_type, age_group = self._normalize_temp_role(char.get("temp_role"))

            safe_hint = role_hint.replace(" ", "_")[:20] or "stranger"
            canonical_id = f"temp_{safe_hint}_{gender}_{age_group}_{char_type}"
            if char_id and char_id != canonical_id:
                id_map[char_id] = canonical_id
            char["character_id"] = canonical_id
            char["is_temp_char"] = True

            resolved.append(char)

        scene_data["characters_on_scene"] = resolved

        if id_map:
            self._rename_character_ids(scene_data, id_map)

        return scene_data

    _SAFE_ID_RE = re.compile(r"^(char_|temp_)")

    def _rename_character_ids(self, scene_data: dict, id_map: dict[str, str]) -> None:
        safe_ids = {k: v for k, v in id_map.items() if self._SAFE_ID_RE.match(k)}
        if safe_ids:
            pattern = re.compile(
                "|".join(re.escape(old_id) for old_id in sorted(safe_ids, key=len, reverse=True))
            )
            _sub = lambda text: (
                pattern.sub(lambda m: safe_ids[m.group(0)], text) if isinstance(text, str) and text else text
            )
        else:
            _sub = lambda text: text

        for field in ("situation", "outcome_description"):
            if scene_data.get(field):
                scene_data[field] = _sub(scene_data[field])

        for entry in scene_data.get("dialogue") or []:
            if entry.get("character_id") in id_map:
                entry["character_id"] = id_map[entry["character_id"]]
            if entry.get("speech"):
                entry["speech"] = _sub(entry["speech"])
            if entry.get("action"):
                entry["action"] = _sub(entry["action"])

        for choice in scene_data.get("choices") or []:
            if choice.get("character_id") in id_map:
                choice["character_id"] = id_map[choice["character_id"]]
            if choice.get("text"):
                choice["text"] = _sub(choice["text"])

        char_states = (scene_data.get("state_changes") or {}).get("char_states")
        if isinstance(char_states, list):
            for entry in char_states:
                if not isinstance(entry, dict):
                    continue
                if entry.get("character_id") in id_map:
                    entry["character_id"] = id_map[entry["character_id"]]
                rel_delta = entry.get("relationship_delta")
                if isinstance(rel_delta, list):
                    for rd in rel_delta:
                        if isinstance(rd, dict) and rd.get("character_id") in id_map:
                            rd["character_id"] = id_map[rd["character_id"]]
                elif isinstance(rel_delta, dict):
                    for old_id, new_id in id_map.items():
                        if old_id in rel_delta:
                            rel_delta[new_id] = rel_delta.pop(old_id)
        elif isinstance(char_states, dict):
            for old_id, new_id in id_map.items():
                if old_id in char_states:
                    char_states[new_id] = char_states.pop(old_id)
            for state in char_states.values():
                if not isinstance(state, dict):
                    continue
                rel_delta = state.get("relationship_delta")
                if rel_delta and isinstance(rel_delta, dict):
                    for old_id, new_id in id_map.items():
                        if old_id in rel_delta:
                            rel_delta[new_id] = rel_delta.pop(old_id)

    def _normalize_temp_role(self, temp_role: object) -> tuple[str, str, str, str]:
        if not isinstance(temp_role, dict):
            temp_role = {}

        role_hint = str(temp_role.get("role_hint") or "").strip()

        gender = temp_role.get("gender")
        if gender not in _VALID_TEMP_GENDERS:
            gender = "female"

        char_type = temp_role.get("suffix")
        if char_type not in _VALID_TEMP_TYPES:
            char_type = "A"

        age_group = temp_role.get("age_group")
        if age_group not in _VALID_TEMP_AGE_GROUPS:
            age_group = _DEFAULT_AGE_GROUP

        return role_hint, gender, char_type, age_group

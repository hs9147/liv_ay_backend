"""
임시 캐릭터 풀 서비스
- AI가 생성한 장면에서 원본 컨텐츠에 없는 단역 감지
- gender + role_keywords 매칭으로 pool에서 이미지 선택
- 캐시: 동일 role_id+gender 조합은 세션 내 동일 이미지 재사용
"""
import logging
import random
import re
from typing import Optional

from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

_VALID_TEMP_GENDERS = {"male", "female", "unknown"}
_VALID_TEMP_TYPES = {"A", "B", "C"}


class TempCharService:
    # 프로세스 공유 클래스 레벨 캐시 — 인스턴스가 새로 생성돼도 유지됨
    _class_pool_cache: list[dict] = []
    _class_pool_loaded: bool = False

    def __init__(self, db: Client):
        self.db = db

    # ── 풀 로드 (프로세스당 1회) ──────────────────────────
    def _load_pool(self) -> None:
        """Firestore에서 활성 풀 전체 로드 (클래스 레벨 캐시)"""
        if TempCharService._class_pool_loaded:
            return
        try:
            docs = (
                self.db.collection("temp_character_pool")
                .where("is_active", "==", True)
                .get()
            )
            TempCharService._class_pool_cache = [d.to_dict() for d in docs]
            TempCharService._class_pool_loaded = bool(TempCharService._class_pool_cache)
            logger.info(f"Temp char pool loaded: {len(TempCharService._class_pool_cache)} entries")
        except Exception as e:
            logger.error(f"Pool load failed: {e}")
            TempCharService._class_pool_cache = []

    def reload_pool(self) -> None:
        """운영팀이 풀 수정 후 강제 갱신 (Admin API에서 호출)"""
        TempCharService._class_pool_loaded = False
        self._load_pool()

    # ── 단역 감지 및 이미지 매칭 ─────────────────────────
    def resolve_scene_characters(
        self,
        scene_data: dict,
        content_character_ids: list[str],
        session_temp_cache: dict,        # {temp_key: pool_id} — 세션 내 일관성
    ) -> dict:
        """
        AI 장면 응답에서 원본 캐릭터에 없는 단역을 감지하고
        temp_character_pool에서 이미지를 매칭하여 scene_data 보완

        session_temp_cache: 같은 단역이 여러 씬에 등장할 때 동일 이미지 재사용
        """
        self._load_pool()

        chars_on_scene = scene_data.get("characters_on_scene", [])
        resolved = []
        id_map: dict[str, str] = {}

        for char in chars_on_scene:
            char_id = char.get("character_id", "")

            # 원본 컨텐츠 캐릭터면 그대로 유지
            if char_id in content_character_ids:
                resolved.append(char)
                continue

            # 단역 감지 — AI가 임의로 생성한 character_id
            role_hint, gender, char_type = self._normalize_temp_role(char.get("temp_role"))

            # role_hint + gender + suffix 조합으로 canonical ID 생성 → 세션 내 동일 인물 일관성
            safe_hint = role_hint.replace(" ", "_")[:20] or "stranger"
            canonical_id = f"temp_{safe_hint}_{gender}_{char_type}"
            if char_id and char_id != canonical_id:
                id_map[char_id] = canonical_id
            char["character_id"] = canonical_id

            pool_id = session_temp_cache.get(canonical_id)

            if pool_id:
                # 세션 캐시 히트 → 같은 이미지 재사용
                pool_entry = next(
                    (p for p in TempCharService._class_pool_cache if p.get("pool_id") == pool_id),
                    None,
                )
            else:
                # 풀에서 새로 매칭
                pool_entry = self._match(role_hint, gender, char_type)
                if pool_entry:
                    session_temp_cache[canonical_id] = pool_entry["pool_id"]

            if pool_entry:
                char["image_url"] = pool_entry["image_url"]
                char["is_temp_char"] = True
                char["temp_pool_id"] = pool_entry["pool_id"]
            else:
                # 풀에 매칭 없음 — 이미지 없이 진행 (프론트에서 기본 실루엣 표시)
                char["image_url"] = None
                char["is_temp_char"] = True
                logger.warning(f"No temp char match: role={role_hint}, gender={gender}")

            resolved.append(char)

        scene_data["characters_on_scene"] = resolved

        # AI가 dialogue/situation/choices에 사용한 단역 character_id를
        # canonical_id로 치환 → 화자 표시 및 TTS 매칭 시 불일치 방지
        if id_map:
            self._rename_character_ids(scene_data, id_map)

        return scene_data

    def _rename_character_ids(self, scene_data: dict, id_map: dict[str, str]) -> None:
        """situation/dialogue/choices/state_changes 내 character_id를 id_map 기준으로 치환."""
        pattern = re.compile(
            "|".join(re.escape(old_id) for old_id in sorted(id_map, key=len, reverse=True))
        )

        def _sub(text):
            return pattern.sub(lambda m: id_map[m.group(0)], text) if isinstance(text, str) and text else text

        for field in ("situation", "outcome_description"):
            if scene_data.get(field):
                scene_data[field] = _sub(scene_data[field])

        # dialogue는 {character_id, speech, action} 엔트리 리스트 — 엔트리별로 치환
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

        char_states = (scene_data.get("state_changes") or {}).get("char_states", {})
        for old_id, new_id in id_map.items():
            if old_id in char_states:
                char_states[new_id] = char_states.pop(old_id)
        for state in char_states.values():
            rel_delta = state.get("relationship_delta")
            if rel_delta:
                for old_id, new_id in id_map.items():
                    if old_id in rel_delta:
                        rel_delta[new_id] = rel_delta.pop(old_id)

    # ── 매칭 로직 ─────────────────────────────────────────
    def _match(
        self,
        role_hint: str,
        gender: str,
        char_type: str = "A",
    ) -> Optional[dict]:
        """
        role_hint(배역 힌트)와 gender로 풀에서 가장 적합한 항목 선택
        1순위: gender + role_keywords 일치 + type 일치
        2순위: gender + role_keywords 일치
        3순위: gender만 일치 (폴백)
        """
        pool = TempCharService._class_pool_cache
        if not pool:
            return None

        role_lower = role_hint.lower().strip()

        # 1순위: gender + keyword + type 모두 일치
        matches_full = [
            p for p in pool
            if p.get("gender") == gender
            and p.get("type") == char_type
            and self._keyword_match(role_lower, p.get("role_keywords", []))
        ]
        if matches_full:
            return random.choice(matches_full)

        # 2순위: gender + keyword 일치
        matches_role = [
            p for p in pool
            if p.get("gender") == gender
            and self._keyword_match(role_lower, p.get("role_keywords", []))
        ]
        if matches_role:
            return random.choice(matches_role)

        # 3순위: gender만 일치 (stranger 타입 우선)
        matches_gender = [
            p for p in pool
            if p.get("gender") == gender
        ]
        if matches_gender:
            # stranger(낯선사람) 타입 우선 선택
            stranger = [
                p for p in matches_gender
                if p.get("role_id") == "stranger"
            ]
            return random.choice(stranger if stranger else matches_gender)

        return None

    def _keyword_match(self, role_hint: str, keywords: list[str]) -> bool:
        """role_hint가 keywords 중 하나와 부분 일치하는지 확인"""
        if not role_hint:
            return False
        for kw in keywords:
            if kw.lower() in role_hint or role_hint in kw.lower():
                return True
        return False

    def _normalize_temp_role(self, temp_role: object) -> tuple[str, str, str]:
        """AI 응답의 temp_role을 (role_hint, gender, char_type)으로 정규화.

        temp_role이 없거나 dict가 아니거나, gender/suffix가 허용 값을 벗어나면
        기본값으로 대체하여 canonical_id가 항상 유효한 형태가 되도록 한다.
        """
        if not isinstance(temp_role, dict):
            temp_role = {}

        role_hint = str(temp_role.get("role_hint") or "").strip()

        gender = temp_role.get("gender")
        if gender not in _VALID_TEMP_GENDERS:
            gender = "female"

        char_type = temp_role.get("suffix")
        if char_type not in _VALID_TEMP_TYPES:
            char_type = "A"

        return role_hint, gender, char_type

    # ── 어드민: 풀 CRUD ──────────────────────────────────
    def add_to_pool(self, data: dict) -> str:
        """임시 캐릭터 풀에 새 항목 추가"""
        import uuid
        pool_id = f"tmp_{uuid.uuid4().hex[:10]}"
        data["pool_id"] = pool_id
        data["is_active"] = True
        self.db.collection("temp_character_pool").document(pool_id).set(data)
        TempCharService._class_pool_loaded = False  # 캐시 무효화
        logger.info(f"Temp char added: {pool_id}")
        return pool_id

    def deactivate(self, pool_id: str) -> None:
        """임시 캐릭터 비활성화 (이미지 삭제 없이)"""
        self.db.collection("temp_character_pool").document(pool_id).update({
            "is_active": False
        })
        TempCharService._class_pool_loaded = False

    def list_pool(
        self,
        gender: Optional[str] = None,
        role_id: Optional[str] = None,
        char_type: Optional[str] = None,
    ) -> list[dict]:
        """풀 목록 조회 (어드민용)"""
        query = self.db.collection("temp_character_pool")
        if gender:
            query = query.where("gender", "==", gender)
        if role_id:
            query = query.where("role_id", "==", role_id)
        if char_type:
            query = query.where("type", "==", char_type)
        return [d.to_dict() for d in query.get()]

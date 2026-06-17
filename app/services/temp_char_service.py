"""
임시 캐릭터 풀 서비스
- AI가 생성한 장면에서 원본 컨텐츠에 없는 단역 감지
- gender + role_keywords + age_group 매칭으로 pool에서 이미지 선택
- 캐시: 동일 role_id+gender 조합은 세션 내 동일 이미지 재사용
- 풀 미매칭 시 이미지 자동 생성 (백그라운드)
"""
import asyncio
import logging
import random
import re
import uuid
import urllib.parse
from typing import Optional

import httpx
from google.cloud.firestore import Client

logger = logging.getLogger(__name__)

_VALID_TEMP_GENDERS = {"male", "female", "unknown"}
_VALID_TEMP_TYPES = {"A", "B", "C"}
_VALID_TEMP_AGE_GROUPS = {"아동", "청소년", "청년", "성인", "중년", "고령"}
_DEFAULT_AGE_GROUP = "성인"

_AGE_GENDER_NOUN = {
    "아동":   {"male": "young boy", "female": "young girl", "unknown": "child"},
    "청소년": {"male": "teenage boy", "female": "teenage girl", "unknown": "teenager"},
    "청년":   {"male": "young man", "female": "young woman", "unknown": "young adult"},
    "성인":   {"male": "man", "female": "woman", "unknown": "adult"},
    "중년":   {"male": "middle-aged man", "female": "middle-aged woman", "unknown": "middle-aged person"},
    "고령":   {"male": "elderly man", "female": "elderly woman", "unknown": "elderly person"},
}
_GENDER_WORD = {"male": "boy", "female": "girl", "unknown": "person"}


class TempCharService:
    _class_pool_cache: list[dict] = []
    _class_pool_loaded: bool = False

    def __init__(self, db: Client):
        self.db = db

    # ── 풀 로드 (프로세스당 1회) ──────────────────────────
    def _load_pool(self) -> None:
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
        TempCharService._class_pool_loaded = False
        self._load_pool()

    # ── 단역 감지 및 이미지 매칭 ─────────────────────────
    def resolve_scene_characters(
        self,
        scene_data: dict,
        content_character_ids: list[str],
        session_temp_cache: dict,
    ) -> dict:
        self._load_pool()

        chars_on_scene = scene_data.get("characters_on_scene", [])
        resolved = []
        id_map: dict[str, str] = {}
        pending_gen: list[dict] = []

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

            pool_id = session_temp_cache.get(canonical_id)

            if pool_id:
                pool_entry = next(
                    (p for p in TempCharService._class_pool_cache if p.get("pool_id") == pool_id),
                    None,
                )
            else:
                pool_entry = self._match(role_hint, gender, char_type, age_group)
                if pool_entry:
                    session_temp_cache[canonical_id] = pool_entry["pool_id"]

            if pool_entry:
                char["image_url"] = pool_entry["image_url"]
                char["is_temp_char"] = True
                char["temp_pool_id"] = pool_entry["pool_id"]
            else:
                char["image_url"] = None
                char["is_temp_char"] = True
                pending_gen.append({
                    "canonical_id": canonical_id,
                    "role_hint": role_hint,
                    "gender": gender,
                    "age_group": age_group,
                })

            resolved.append(char)

        scene_data["characters_on_scene"] = resolved

        if id_map:
            self._rename_character_ids(scene_data, id_map)

        if pending_gen:
            scene_data["_pending_temp_gen"] = pending_gen

        return scene_data

    def _rename_character_ids(self, scene_data: dict, id_map: dict[str, str]) -> None:
        pattern = re.compile(
            "|".join(re.escape(old_id) for old_id in sorted(id_map, key=len, reverse=True))
        )

        def _sub(text):
            return pattern.sub(lambda m: id_map[m.group(0)], text) if isinstance(text, str) and text else text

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

    # ── 매칭 로직 ─────────────────────────────────────────
    def _match(
        self,
        role_hint: str,
        gender: str,
        char_type: str = "A",
        age_group: str = _DEFAULT_AGE_GROUP,
    ) -> Optional[dict]:
        pool = TempCharService._class_pool_cache
        if not pool:
            return None

        role_lower = role_hint.lower().strip()

        # 1순위: gender + keyword + type + age_group
        m = [
            p for p in pool
            if p.get("gender") == gender
            and p.get("type") == char_type
            and p.get("age_group") == age_group
            and self._keyword_match(role_lower, p.get("role_keywords", []))
        ]
        if m:
            return random.choice(m)

        # 2순위: gender + keyword + age_group
        m = [
            p for p in pool
            if p.get("gender") == gender
            and p.get("age_group") == age_group
            and self._keyword_match(role_lower, p.get("role_keywords", []))
        ]
        if m:
            return random.choice(m)

        # 3순위: gender + keyword (연령 무시)
        m = [
            p for p in pool
            if p.get("gender") == gender
            and self._keyword_match(role_lower, p.get("role_keywords", []))
        ]
        if m:
            return random.choice(m)

        # 4순위: gender + age_group (stranger 우선)
        m = [p for p in pool if p.get("gender") == gender and p.get("age_group") == age_group]
        if m:
            stranger = [p for p in m if p.get("role_id") == "stranger"]
            return random.choice(stranger if stranger else m)

        # 5순위: gender만 일치
        m = [p for p in pool if p.get("gender") == gender]
        if m:
            stranger = [p for p in m if p.get("role_id") == "stranger"]
            return random.choice(stranger if stranger else m)

        return None

    def _keyword_match(self, role_hint: str, keywords: list[str]) -> bool:
        if not role_hint:
            return False
        for kw in keywords:
            if kw.lower() in role_hint or role_hint in kw.lower():
                return True
        return False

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

    # ── 자동 이미지 생성 (백그라운드) ────────────────────────
    async def auto_generate_missing(self, scene_data: dict, session_temp_cache: dict) -> None:
        """resolve_scene_characters에서 풀 미매칭된 단역의 이미지를 자동 생성.
        백그라운드 태스크로 실행 — 현재 장면에는 반영 안 됨, 다음 등장 시 사용."""
        pending = scene_data.pop("_pending_temp_gen", None)
        if not pending:
            return

        for spec in pending:
            try:
                entry = await self._generate_and_register(
                    spec["role_hint"], spec["gender"], spec["age_group"],
                )
                if entry:
                    session_temp_cache[spec["canonical_id"]] = entry["pool_id"]
            except Exception as e:
                logger.warning(f"Auto-generate temp char failed ({spec}): {e}")

    async def _generate_and_register(
        self, role_hint: str, gender: str, age_group: str,
    ) -> Optional[dict]:
        from app.core.config import get_settings
        settings = get_settings()

        age_noun = _AGE_GENDER_NOUN.get(age_group, {}).get(gender, "person")
        gender_word = _GENDER_WORD.get(gender, "person")
        hint_en = role_hint if role_hint.isascii() else ""
        prompt = (
            f"anime style, 1{gender_word}, {age_noun}"
            + (f", {hint_en}" if hint_en else "")
            + ", solo, simple background, full body, best quality"
        )
        negative = "lowres, bad anatomy, bad hands, missing fingers, worst quality, text, watermark, signature"

        raw_url = await self._call_provider(prompt, negative, settings)
        if not raw_url:
            return None

        image_bytes = await self._download_image(raw_url)
        pool_id = f"tmp_auto_{uuid.uuid4().hex[:10]}"
        path = f"temp_chars/auto/{pool_id}.webp"
        gs_url = self._upload_to_gcs(image_bytes, path, settings)

        entry = {
            "pool_id": pool_id,
            "gender": gender,
            "role_id": "auto_generated",
            "role_keywords": [role_hint] if role_hint else [],
            "type": "A",
            "age_group": age_group,
            "image_url": gs_url,
            "is_active": True,
            "auto_generated": True,
        }
        self.db.collection("temp_character_pool").document(pool_id).set(entry)
        TempCharService._class_pool_cache.append(entry)
        logger.info(f"Auto-generated temp char: {pool_id} ({gender}/{age_group}/{role_hint})")
        return entry

    async def _call_provider(self, prompt: str, negative: str, settings) -> Optional[str]:
        if settings.fal_api_key:
            return await self._call_fal(prompt, settings)
        if settings.replicate_api_token:
            return await self._call_replicate(prompt, negative, settings)
        logger.warning("No image provider configured for temp char auto-generation")
        return None

    async def _call_fal(self, prompt: str, settings) -> str:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"https://fal.run/{settings.fal_model_id}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "prompt": prompt,
                    "image_size": {"width": 512, "height": 768},
                    "num_inference_steps": 20,
                },
            )
            resp.raise_for_status()
            return resp.json()["images"][0]["url"]

    async def _call_replicate(self, prompt: str, negative: str, settings) -> str:
        import replicate as replicate_lib
        client = replicate_lib.Client(api_token=settings.replicate_api_token)
        model_id = settings.image_model_anime
        output = client.run(model_id, input={
            "prompt": prompt,
            "negative_prompt": negative,
            "width": 512,
            "height": 768,
            "num_inference_steps": 20,
        })
        result = str(output[0]) if isinstance(output, list) else str(output)
        if not result.startswith("http"):
            raise ValueError(f"Invalid Replicate output: {result}")
        return result

    async def _download_image(self, url: str) -> bytes:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content

    def _upload_to_gcs(self, data: bytes, path: str, settings) -> str:
        from google.cloud import storage
        bucket = storage.Client().bucket(settings.gcs_bucket_name)
        blob = bucket.blob(path)
        encoded_path = urllib.parse.quote(path, safe="")
        token = str(uuid.uuid4())
        gs_url = (
            f"https://firebasestorage.googleapis.com/v0/b/"
            f"{bucket.name}/o/{encoded_path}?alt=media&token={token}"
        )
        blob.metadata = {"firebaseStorageDownloadTokens": token}
        blob.upload_from_string(data, content_type="image/webp")
        return gs_url

    # ── 어드민: 풀 CRUD ──────────────────────────────────
    def add_to_pool(self, data: dict) -> str:
        pool_id = f"tmp_{uuid.uuid4().hex[:10]}"
        data["pool_id"] = pool_id
        data["is_active"] = True
        self.db.collection("temp_character_pool").document(pool_id).set(data)
        TempCharService._class_pool_loaded = False
        logger.info(f"Temp char added: {pool_id}")
        return pool_id

    def deactivate(self, pool_id: str) -> None:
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
        query = self.db.collection("temp_character_pool")
        if gender:
            query = query.where("gender", "==", gender)
        if role_id:
            query = query.where("role_id", "==", role_id)
        if char_type:
            query = query.where("type", "==", char_type)
        return [d.to_dict() for d in query.get()]

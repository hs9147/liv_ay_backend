"""
이미지/동영상 생성 서비스
- 캐릭터 이미지:  1보석 (creator dashboard)
- 장면 이미지:    2보석 (gameplay)
- 장면 동영상:   10보석 (gameplay)
- 스타일별 AI 모델 환경변수 라우팅
- 생성된 미디어 및 원본 장면 컨텍스트 Firebase Storage 저장
- Firestore media_library 메타데이터 저장 (24시간 만료)
- 실패 시 100% 보석 환불
"""
import io
import json
import uuid
import logging
import httpx
import base64
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from google.cloud.firestore import Client
from google.cloud import storage

import urllib.parse
import uuid

from app.core.config import get_settings
from app.models.image import (
    ImageStyle, ImageTarget,
    STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP, STYLE_MODEL_MAP,
)
from app.models.transaction import TransactionType
from app.services.prompt_builder import PromptBuilder
from app.services.prompt_gen_service import PromptGenService
from app.services.credit_engine import CreditEngine
from app.services.monitor_service import MonitorService
from app.models.monitor import RequestType

import replicate

logger = logging.getLogger(__name__)

settings = get_settings()

IMAGE_GEM_COST = 1
SCENE_IMAGE_GEM_COST = 2
ANIMAGINE_WIDTH = 832
ANIMAGINE_HEIGHT = 1216


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cover_count_tag(chars: list[dict]) -> str:
    genders = [(c.get("static") or {}).get("gender", "") for c in chars]
    n = len(chars)
    male = genders.count("male")
    female = genders.count("female")
    if n == 1:
        return "1girl" if female else "1boy" if male else "1person"
    if n == 2:
        if female == 2: return "2girls"
        if male == 2: return "2boys"
        return "1boy, 1girl"
    # n == 3
    if female == 3: return "3girls"
    if male == 3: return "3boys"
    if female == 2: return "2girls, 1boy"
    return "1girl, 2boys"


def _cover_char_desc(static: dict) -> str:
    parts = []
    for key in ("appearance", "face", "initial_hair", "initial_outfit"):
        val = static.get(key, "")
        if val:
            parts.append(val[:50])
    return ", ".join(parts)


class ImageGenService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)
        self.prompt_builder = PromptBuilder()
        self.prompt_gen = PromptGenService()
        self.monitor = MonitorService(db)

    # ── 캐릭터 이미지 (creator dashboard, 1보석) ─────────
    async def _generate_character(
        self,
        uid: str,
        content_id: str,
        target: ImageTarget,
        style: ImageStyle,
        character_id: Optional[str] = None,
        prompt_override: Optional[str] = None,
    ) -> dict:

        try:
            self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)
        except ValueError as e:
            raise ValueError(str(e))

        try:
            tx = self.credit.apply_gem(
                uid=uid,
                amount=-IMAGE_GEM_COST,
                rate=0,
                tx_type=TransactionType.IMAGE_GEN,
                content_id=content_id,
            )
            gem_balance = tx["balance_after"]
        except ValueError:
            raise ValueError("Insufficient gem balance")

        try:
            positive, negative = await self._build_prompt(
                content_id, target, character_id, style, prompt_override
            )
            raw_url = await self._call_provider(positive, negative, target, style)
            gs_url = await self._save_to_storage(raw_url, uid, content_id, target, character_id, style)

            try:
                self._expire_previous_in_use(uid, "character", content_id, character_id or "")
                await self._save_media_metadata(
                    uid=uid,
                    media_type="character",
                    url=gs_url,
                    scene_id="",
                    content_id=content_id,
                    context_path="",
                    character_id=character_id or "",
                    in_use=True,
                )
            except Exception as _me:
                logger.warning(f"Failed to save character image to media library: {_me}")

            if character_id and target == ImageTarget.CHARACTER:
                try:
                    priv_doc = self.db.collection("contents_private").document(content_id).get()
                    if priv_doc.exists:
                        characters = (priv_doc.to_dict() or {}).get("characters", [])
                        for char in characters:
                            if char.get("character_id") == character_id:
                                char.setdefault("static", {})["base_image_url"] = gs_url
                                break
                        self.db.collection("contents_private").document(content_id).update({"characters": characters})
                except Exception as _ue:
                    logger.warning(f"Failed to update character base_image_url: {_ue}")

            logger.info(f"Character image generated: {gs_url}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {
                "image_url": gs_url,
                "gem_spent": IMAGE_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
                "is_cached": False,
            }

        except Exception as e:
            logger.error(f"Character image generation failed: {e}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            try:
                self.credit.apply_gem(
                    uid=uid,
                    amount=IMAGE_GEM_COST,
                    rate=0,
                    tx_type=TransactionType.IMAGE_GEN_REFUND,
                    content_id=content_id,
                )
            except Exception as re:
                logger.error(f"Gem refund failed: {re}")
            raise ValueError(f"Image generation failed ({e}). Gem has been refunded.")

    # ── 표지 이미지 생성 (content creation, 1보석) ────────────
    async def generate_cover(
        self,
        uid: str,
        content_id: str,
        character_ids: list[str],
        style: ImageStyle = ImageStyle.ANIME,
        prompt_override: Optional[str] = None,
    ) -> dict:
        """
        콘텐츠 표지 이미지 생성.
        character_ids 있으면 캐릭터 외형 설명 반영, 없으면 배경/분위기 위주 프롬프트.
        생성 후 contents_public.thumbnail_url 갱신.
        """
        try:
            tx = self.credit.apply_gem(
                uid=uid,
                amount=-IMAGE_GEM_COST,
                rate=0,
                tx_type=TransactionType.COVER_GEN,
                content_id=content_id,
            )
            gem_balance = tx["balance_after"]
        except ValueError:
            raise ValueError("Insufficient gem balance")

        try:
            priv_doc = self.db.collection("contents_private").document(content_id).get()
            if not priv_doc.exists:
                raise ValueError("Content not found")
            priv_data = priv_doc.to_dict()

            if prompt_override:
                style_tag = STYLE_PROMPT_MAP.get(style, "")
                positive = f"{style_tag}, {prompt_override}"
                negative = STYLE_NEGATIVE_MAP.get(style, "")
                ref_urls: list[str] = []
            else:
                pub_doc = self.db.collection("contents_public").document(content_id).get()
                pub_data = pub_doc.to_dict() if pub_doc.exists else {}
                title = pub_data.get("title", "")
                synopsis = priv_data.get("synopsis", "") or pub_data.get("synopsis", "")

                char_map = {c.get("character_id"): c for c in priv_data.get("characters", [])}
                selected = [char_map[cid] for cid in character_ids[:3] if cid in char_map]
                chars_static = [c.get("static", {}) for c in selected]
                ref_urls = [
                    s.get("base_image_url") for s in chars_static if s.get("base_image_url")
                ]

                positive, negative = await self.prompt_gen.cover_prompt(
                    title, synopsis, chars_static, style
                )

            raw_url = await self._call_provider(positive, negative, ImageTarget.COVER, style, ref_urls=ref_urls)
            gs_url = await self._save_to_storage(raw_url, uid, content_id, ImageTarget.COVER, None, style)
           
            self.db.collection("contents_public").document(content_id).update({"thumbnail_url": gs_url})

            try:
                self._expire_previous_in_use(uid, "cover", content_id)
                await self._save_media_metadata(
                    uid=uid,
                    media_type="cover",
                    url=gs_url,
                    scene_id="",
                    content_id=content_id,
                    context_path="",
                    in_use=True,
                )
            except Exception as _me:
                logger.warning(f"Failed to save cover image to media library: {_me}")

            logger.info(f"Cover image generated: {gs_url}")
            return {"thumbnail_url": gs_url, "gem_spent": IMAGE_GEM_COST, "gem_balance": gem_balance}

        except Exception as e:
            logger.error(f"Cover image generation failed: {e}")
            try:
                self.credit.apply_gem(
                    uid=uid,
                    amount=IMAGE_GEM_COST,
                    rate=0,
                    tx_type=TransactionType.COVER_GEN_REFUND,
                    content_id=content_id,
                )
            except Exception as re:
                logger.error(f"Gem refund failed: {re}")
            raise ValueError("Cover image generation failed. Gem has been refunded.")

    def _build_cover_prompt(
        self, priv_data: dict, character_ids: list[str], style: ImageStyle,
        prompt_override: Optional[str] = None,
    ) -> tuple[str, str]:
        style_tag = STYLE_PROMPT_MAP.get(style, "")
        neg = STYLE_NEGATIVE_MAP.get(style, "")

        if prompt_override:
            return f"{style_tag}, {prompt_override}", neg

        # 최대 3명, 입력 순서 유지
        selected_ids = character_ids[:3] if character_ids else []
        char_map = {c.get("character_id"): c for c in priv_data.get("characters", [])}
        chars = [char_map[cid] for cid in selected_ids if cid in char_map]

        if chars:
            count_tag = _cover_count_tag(chars)
            char_descs = [_cover_char_desc(c.get("static") or {}) for c in chars]
            char_descs = [d for d in char_descs if d]
            synopsis = priv_data.get("synopsis", "")[:100]
            parts = [
                style_tag,
                "book cover art", "story illustration", "dramatic composition",
                count_tag,
                *char_descs,
                synopsis,
            ]
            positive = ", ".join(p for p in parts if p)
            return positive, neg

        # 캐릭터 없음 — 배경/분위기 위주
        synopsis = priv_data.get("synopsis", "")[:200]
        bg = priv_data.get("background", {})
        era = bg.get("era", "modern")
        bg_desc = bg.get("description", "")[:100]
        pos = (
            f"{style_tag}, book cover art, no humans, atmospheric illustration, "
            f"{era} setting, {bg_desc}, {synopsis}, dramatic mood, detailed environment"
        )
        return pos.strip(", "), neg

    # ── 장면 이미지 생성 (gameplay, 2보석) ────────────────
    async def _generate_image(
        self,
        uid: str,
        session_id: str,
        scene_id: str,
        style: ImageStyle,
    ) -> dict:
        scene_data, content_id = self._fetch_scene(session_id)

        context_path = f"media/context/{content_id}/{scene_id}.json"
        context_bytes = json.dumps(scene_data, ensure_ascii=False, default=str).encode()
        await self._upload_bytes_to_storage(
            context_bytes, "json", context_path, content_type="application/json"
        )

        try:
            tx = self.credit.apply_gem(
                uid=uid,
                amount=-SCENE_IMAGE_GEM_COST,
                rate=0,
                tx_type=TransactionType.SCENE_IMAGE_GEN,
                content_id=content_id,
            )
            gem_balance = tx["balance_after"]
        except ValueError:
            raise ValueError("Insufficient gem balance")

        try:
            chars_info = self._get_scene_chars_info(content_id, scene_data)
            ref_urls = [c.get("base_image_url") for c in chars_info if c.get("base_image_url")]
            positive, negative = await self.prompt_gen.scene_prompt(scene_data, chars_info, style)
            raw_url = await self._call_provider(positive, negative, ImageTarget.SCENE, style, ref_urls=ref_urls)
            gs_url = await self._save_to_storage(raw_url, uid,content_id, ImageTarget.SCENE, None, style)

            media_id = await self._save_media_metadata(
                uid=uid,
                media_type="image",
                url=gs_url,
                scene_id=scene_id,
                content_id=content_id,
                context_path=context_path,
            )

            try:
                self.db.collection("gameSessions").document(session_id).update({
                    "current_scene.background_image_url": gs_url,
                })
            except Exception as _se:
                logger.warning(f"Failed to update session background_image_url: {_se}")

            logger.info(f"Scene image generated: {gs_url}")
            return {
                "image_url": gs_url,
                "gem_spent": SCENE_IMAGE_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
                "media_id": media_id,
            }

        except Exception as e:
            logger.error(f"Scene image generation failed: {e}")
            try:
                self.credit.apply_gem(
                    uid=uid,
                    amount=SCENE_IMAGE_GEM_COST,
                    rate=0,
                    tx_type=TransactionType.SCENE_IMAGE_GEN_REFUND,
                    content_id=content_id,
                )
            except Exception as re:
                logger.error(f"Gem refund failed: {re}")
            raise ValueError("Scene image generation failed. Gem has been refunded.")

    # ── 장면 컨텍스트 조회 ────────────────────────────────
    def _fetch_scene(self, session_id: str) -> tuple[dict, str]:
        doc = self.db.collection("gameSessions").document(session_id).get()
        if not doc.exists:
            raise ValueError("Game session not found")
        data = doc.to_dict() or {}
        content_id = data.get("content_id", "")
        return (data.get("current_scene") or {}), content_id

    # ── 장면 프롬프트 빌드 ────────────────────────────────
    def _build_scene_prompt(self, scene_data: dict, style: ImageStyle) -> tuple[str, str]:
        style_tag = STYLE_PROMPT_MAP.get(style, "")
        negative = STYLE_NEGATIVE_MAP.get(style, "")

        parts = [style_tag]
        situation = scene_data.get("situation", "")
        if situation:
            parts.append(situation[:200])

        chars = (
            scene_data.get("charactersOnScene")
            or scene_data.get("characters_on_scene")
            or []
        )
        char_names = [
            c.get("characterId") or c.get("character_id", "")
            for c in chars if isinstance(c, dict)
        ]
        char_names = [n for n in char_names if n]
        if char_names:
            parts.append(", ".join(char_names))

        positive = ", ".join(p for p in parts if p)
        return positive, negative

    # ── 미디어 메타데이터 Firestore 저장 ─────────────────
    async def _save_media_metadata(
        self,
        uid: str,
        media_type: str,
        url: str,
        scene_id: str,
        content_id: str,
        context_path: str,
        expires_hours: int = 24,
        character_id: str = "",
        in_use: bool = False,
    ) -> str:
        """in_use=True이면 expires_at=None(만료 없음), False이면 expires_hours 후 만료."""
        media_id = uuid.uuid4().hex
        now = _now()
        self.db.collection("media_library").document(media_id).set({
            "uid": uid,
            "type": media_type,
            "url": url,
            "scene_id": scene_id,
            "content_id": content_id,
            "character_id": character_id,
            "context_path": context_path,
            "created_at": now,
            "expires_at": None if in_use else now + timedelta(hours=expires_hours),
        })
        return media_id

    def _expire_previous_in_use(
        self,
        uid: str,
        media_type: str,
        content_id: str,
        character_id: str = "",
    ) -> None:
        """현재 사용 중(expires_at=None)인 동일 콘텐츠/캐릭터의 이전 이미지를 24시간 후 만료로 전환."""
        query = (
            self.db.collection("media_library")
            .where("uid", "==", uid)
            .where("type", "==", media_type)
            .where("content_id", "==", content_id)
            .where("expires_at", "==", None)
        )
        if character_id:
            query = query.where("character_id", "==", character_id)
        deadline = _now() + timedelta(hours=24)
        for doc in query.stream():
            doc.reference.update({"expires_at": deadline})

    # ── 이전 이미지 적용 ──────────────────────────────────
    def apply_media(self, uid: str, media_id: str) -> dict:
        """media_library 항목을 콘텐츠에 적용.
        - cover: contents_public.thumbnail_url 갱신
        - character: characters[].static.base_image_url 갱신
        기존 사용 중 이미지는 24시간 만료로 전환, 이 항목은 expires_at=None으로 설정.
        """
        doc_ref = self.db.collection("media_library").document(media_id)
        doc = doc_ref.get()
        if not doc.exists:
            raise ValueError("미디어를 찾을 수 없습니다.")
        data = doc.to_dict() or {}
        if data.get("uid") != uid:
            raise ValueError("접근 권한이 없습니다.")

        media_type = data.get("type")
        content_id = data.get("content_id", "")
        character_id = data.get("character_id", "")
        url = data.get("url", "")

        if media_type == "cover":
            self._expire_previous_in_use(uid, "cover", content_id)
            self.db.collection("contents_public").document(content_id).update({"thumbnail_url": url})

        elif media_type == "character":
            if not character_id:
                raise ValueError("character_id가 없는 미디어입니다.")
            self._expire_previous_in_use(uid, "character", content_id, character_id)
            priv_doc = self.db.collection("contents_private").document(content_id).get()
            if not priv_doc.exists:
                raise ValueError("콘텐츠를 찾을 수 없습니다.")
            characters = (priv_doc.to_dict() or {}).get("characters", [])
            updated = False
            for char in characters:
                if char.get("character_id") == character_id:
                    char.setdefault("static", {})["base_image_url"] = url
                    updated = True
                    break
            if not updated:
                raise ValueError("캐릭터를 찾을 수 없습니다.")
            self.db.collection("contents_private").document(content_id).update({"characters": characters})

        else:
            raise ValueError(f"적용할 수 없는 미디어 타입입니다: {media_type}")

        doc_ref.update({"expires_at": None})
        return {"media_id": media_id, "type": media_type, "url": url}

    # ── 프롬프트 빌드 (캐릭터) ───────────────────────────
    async def _build_prompt(
        self,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
        prompt_override: Optional[str],
    ) -> tuple[str, str]:
        if prompt_override:
            style_tag = STYLE_PROMPT_MAP.get(style, "")
            neg = STYLE_NEGATIVE_MAP.get(style, "")
            return f"{style_tag}, {prompt_override}", neg

        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            raise ValueError("Content not found")
        priv_data = priv_doc.to_dict()

        if target == ImageTarget.CHARACTER:
            if not character_id:
                raise ValueError("character_id required for character image")
            char = next(
                (c for c in priv_data.get("characters", []) if c.get("character_id") == character_id),
                None,
            )
            if not char:
                raise ValueError("Character not found")
            static = char.get("static") or {}
            return await self.prompt_gen.character_prompt(static, style)
        else:
            bg = priv_data.get("background", {})
            return self.prompt_builder.build_background_prompt(bg, style)

    # ── 스타일별 모델 선택 ───────────────────────────────
    def _get_model_for_style(self, style: ImageStyle) -> str:
        mapping = {
            ImageStyle.ANIME:          settings.image_model_anime,
            ImageStyle.WEBTOON:        settings.image_model_webtoon,
            ImageStyle.SEMI_REALISTIC: settings.image_model_semi_realistic,
            ImageStyle.REALISTIC:      settings.image_model_realistic,
        }
        return mapping.get(style) or STYLE_MODEL_MAP.get(style, settings.replicate_model_id)

    # ── 이미지 제공자 라우팅 ─────────────────────────────
    async def _call_provider(
        self,
        positive: str,
        negative: str,
        target: ImageTarget,
        style: ImageStyle = ImageStyle.ANIME,
        ref_urls: list[str] | None = None,
    ) -> str:
        provider = settings.image_provider
        w = ANIMAGINE_WIDTH
        h = ANIMAGINE_HEIGHT

        if ref_urls:
            if provider == "sdwebui":
                return await self._call_sd_webui_img2img(positive, negative, w, h, ref_urls)
            elif provider == "replicate":
                return await self._call_replicate_img2img(positive, negative, w, h, style, ref_urls)
            elif provider == "fal":
                return await self._call_fal_img2img(positive, negative, w, h, ref_urls)
            # ref_urls 미지원 provider는 아래 txt2img 흐름으로 fall-through

        if provider == "sdwebui":
            return await self._call_sd_webui(positive, negative, w, h)
        elif provider == "replicate":
            return await self._call_replicate(positive, negative, w, h, style)
        elif provider == "fal":
            return await self._call_fal(positive, negative, w, h)
        elif provider == "huggingface":
            return await self._call_huggingface(positive, negative, w, h)
        else:
            raise ValueError(f"Unknown image provider: {provider}")

    # ── img2img (IP-Adapter + OpenPose) ──────────────────

    async def _url_to_base64(self, url: str) -> str:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return base64.b64encode(resp.content).decode()

    async def _call_sd_webui_img2img(
        self, positive: str, negative: str, w: int, h: int, ref_urls: list[str]
    ) -> str:
        ref_b64 = await self._url_to_base64(ref_urls[0])
        cn_args = []
        if settings.sdwebui_openpose_model:
            cn_args.append({
                "enabled": True, "image": ref_b64,
                "model": settings.sdwebui_openpose_model,
                "module": "openpose_full", "weight": 0.8,
                "resize_mode": "Just Resize",
            })
        if settings.sdwebui_ip_adapter_model:
            cn_args.append({
                "enabled": True, "image": ref_b64,
                "model": settings.sdwebui_ip_adapter_model,
                "module": "ip-adapter", "weight": 0.7,
                "resize_mode": "Just Resize",
            })
        payload: dict = {
            "init_images": [ref_b64],
            "denoising_strength": 0.75,
            "prompt": positive,
            "negative_prompt": negative,
            "width": int(w), "height": int(h),
            "steps": 20, "cfg_scale": 7.0,
            "sampler_name": "DPM++ 2M Karras",
        }
        if cn_args:
            payload["alwayson_scripts"] = {"controlnet": {"args": cn_args}}

        upload_dir = Path("static/generated")
        upload_dir.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"{settings.local_api_url}/sdapi/v1/img2img", json=payload
            )
            resp.raise_for_status()
            image_base64 = resp.json()["images"][0]
            file_name = f"{uuid.uuid4()}.png"
            (upload_dir / file_name).write_bytes(base64.b64decode(image_base64))
            return f"{settings.base_url}/static/generated/{file_name}"

    async def _call_replicate_img2img(
        self, positive: str, negative: str, w: int, h: int, style: ImageStyle, ref_urls: list[str]
    ) -> str:
        if not settings.replicate_api_token:
            raise ValueError("REPLICATE_API_TOKEN not configured")
        model = settings.replicate_img2img_model or self._get_model_for_style(style)
        try:
            client = replicate.Client(api_token=settings.replicate_api_token)
            output = client.run(
                model,
                input={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "image": ref_urls[0],
                    "width": int(w), "height": int(h),
                    "num_inference_steps": 28,
                    "guidance_scale": 7.0,
                    "strength": 0.75,
                },
            )
            result = str(output[0]) if isinstance(output, list) else str(output)
            if not result.startswith("http"):
                raise ValueError(f"Invalid Replicate output: {result}")
            return result
        except Exception as e:
            logger.exception("Replicate img2img failed")
            raise ValueError(f"Replicate img2img error: {e}")

    async def _call_fal_img2img(
        self, positive: str, negative: str, w: int, h: int, ref_urls: list[str]
    ) -> str:
        if not settings.fal_api_key:
            raise ValueError("FAL_API_KEY not configured")
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"https://fal.run/{settings.fal_ip_adapter_model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "image_url": ref_urls[0],
                    "width": int(w), "height": int(h),
                    "num_inference_steps": 28,
                },
            )
            resp.raise_for_status()
            return resp.json()["images"][0]["url"]

    # ── 장면 캐릭터 정보 조회 ─────────────────────────────

    def _get_scene_chars_info(self, content_id: str, scene_data: dict) -> list[dict]:
        """장면 등장 캐릭터의 static 정보(base_image_url 포함) 반환."""
        chars_on_scene = (
            scene_data.get("charactersOnScene")
            or scene_data.get("characters_on_scene")
            or []
        )
        char_ids = [
            c.get("characterId") or c.get("character_id", "")
            for c in chars_on_scene if isinstance(c, dict)
        ]
        char_ids = [cid for cid in char_ids if cid]
        if not char_ids:
            return []
        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            return []
        char_map = {
            c.get("character_id"): c.get("static", {})
            for c in (priv_doc.to_dict() or {}).get("characters", [])
        }
        return [char_map[cid] for cid in char_ids if cid in char_map]

    # ── txt2img 제공자 ────────────────────────────────────

    async def _call_sd_webui(self, positive: str, negative: str, w: int, h: int) -> str:
        upload_dir = Path("static/generated")
        upload_dir.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(timeout=60) as client:
            payload = {
                "prompt": positive,
                "negative_prompt": negative,
                "width": int(w),
                "height": int(h),
                "steps": 20,
                "cfg_scale": 7.0,
                "sampler_name": "DPM++ 2M Karras",
            }
            resp = await client.post(
                f"{settings.local_api_url}/sdapi/v1/txt2img",
                json=payload,
            )
            if resp.status_code != 200:
                logger.error(f"SD WebUI Error: {resp.text}")
            resp.raise_for_status()
            data = resp.json()
            image_base64 = data["images"][0]
            file_name = f"{uuid.uuid4()}.png"
            file_path = upload_dir / file_name
            with open(file_path, "wb") as f:
                f.write(base64.b64decode(image_base64))
            return f"{settings.base_url}/static/generated/{file_name}"

    async def _call_replicate(
        self,
        positive: str,
        negative: str,
        w: int,
        h: int,
        style: ImageStyle = ImageStyle.ANIME,
    ) -> str:
        if not settings.replicate_api_token:
            raise ValueError("REPLICATE_API_TOKEN not configured")
        model_id = self._get_model_for_style(style)
        try:
            client = replicate.Client(api_token=settings.replicate_api_token)
            output = client.run(
                model_id,
                input={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "width": int(w),
                    "height": int(h),
                    "num_inference_steps": 28,
                    "guidance_scale": 7.0,
                    "quality_selector": "Standard v3.1",
                },
            )
            if isinstance(output, list):
                if not output:
                    raise ValueError("Replicate returned empty output")
                return str(output[0])
            result = str(output)
            if not result.startswith("http"):
                raise ValueError(f"Invalid Replicate output: {result}")
            return result
        except Exception as e:
            logger.exception("Replicate generation failed")
            raise ValueError(f"Replicate error: {str(e)}")

    async def _call_fal(self, positive: str, negative: str, w: int, h: int) -> str:
        if not settings.fal_api_key:
            raise ValueError("FAL_API_KEY not configured")
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://fal.run/fal-ai/fast-animagine",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "image_size": {"width": w, "height": h},
                    "num_inference_steps": 28,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return data["images"][0]["url"]

    async def _call_huggingface(self, positive: str, negative: str, w: int, h: int) -> str:
        if not settings.huggingface_endpoint:
            raise ValueError("HUGGINGFACE_ENDPOINT not configured")
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                settings.huggingface_endpoint,
                json={
                    "inputs": positive,
                    "parameters": {
                        "negative_prompt": negative,
                        "width": w,
                        "height": h,
                        "num_inference_steps": 28,
                    },
                },
            )
            resp.raise_for_status()
            return await self._upload_bytes_to_storage(resp.content, "webp")

    # ── Storage 저장 ──────────────────────────────────────
    async def _save_to_storage(
        self,
        raw_url: str,
        uid: str,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
    ) -> str:
        timestamp = int(datetime.now().timestamp())
        if target == ImageTarget.CHARACTER:
            path = f"generated/{uid}/{content_id}/{timestamp}_{character_id}_{style.value}.webp"
        elif target == ImageTarget.COVER:
            path = f"generated/{uid}/{content_id}/{timestamp}_cover_{style.value}.webp"
        else:
            path = f"generated/{uid}/{content_id}/{timestamp}_scene_{style.value}.webp"

        webp_bytes = await self._save_to_storage_with_path(raw_url, path)
        return await self._upload_bytes_to_storage(uid, webp_bytes, "webp", path)

    async def _save_to_storage_with_path(self, raw_url: str, path: str) -> bytes:
        """URL에서 이미지 다운로드 → WebP 변환 → bytes 반환 (실패 시 원본 URL 반환)"""
        try:
            if raw_url.startswith("file://"):
                local_path = raw_url[7:]
                with open(local_path, "rb") as f:
                    image_bytes = f.read()
            else:
                async with httpx.AsyncClient(timeout=30) as client:
                    resp = await client.get(raw_url)
                    resp.raise_for_status()
                    image_bytes = resp.content

            return self._convert_to_webp(image_bytes)
        except Exception as e:
            logger.warning(f"Storage save failed, returning raw URL: {e}")
            return raw_url

    def _convert_to_webp(self, image_bytes: bytes) -> bytes:
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=85, method=6)
            return buf.getvalue()
        except ImportError:
            logger.warning("PIL not installed — skipping WebP conversion")
            return image_bytes

    async def _upload_bytes_to_storage(
        self,
        uid: str,
        data: bytes,
        fmt: str,
        path: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> str:
        if path is None:
            path = f"generated/{uuid.uuid4().hex}.{fmt}"
        if content_type is None:
            content_type = f"image/{fmt}"
        try:
           
            bucket_name = get_settings().gcs_bucket_name
            client = storage.Client()
            bucket = client.bucket(bucket_name)

            blob = bucket.blob(path)
    
            encoded_path = urllib.parse.quote(path, safe="")

            token = str(uuid.uuid4())
            gs_url = (
                f"https://firebasestorage.googleapis.com/v0/b/"
                f"{bucket.name}/o/"
                f"{encoded_path}"
                f"?alt=media&token={token}"
            )

            blob.upload_from_string(data, content_type=content_type)

            return gs_url

        except Exception as e:
            logger.error(f"GCS upload failed: {e}")
            raise

    # ── 캐시 ─────────────────────────────────────────────
    async def _check_cache(
        self,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
    ) -> Optional[str]:
        try:
            doc = self.db.collection("contents_private").document(content_id).get()
            if not doc.exists:
                return None
            cache = (doc.to_dict() or {}).get("image_cache", {})
            key = f"{target}_{character_id}_{style}" if character_id else f"{target}_{style}"
            return cache.get(key)
        except Exception:
            return None

    def _get_gem_balance(self, uid: str) -> int:
        try:
            data = self.db.collection("users").document(uid).get().to_dict() or {}
            return data.get("credits", {}).get("gem", 0)
        except Exception:
            return 0

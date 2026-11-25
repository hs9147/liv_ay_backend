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
import uuid
import logging
import httpx
import base64
from datetime import datetime, timezone, timedelta
from typing import Optional

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

import urllib.parse

from app.core.config import get_settings
from app.shared.self_model import SelfModelUnavailable, sd_generate, self_model_requested
from app.core.errors import AppError
from app.utils.scene import fetch_session_scene, fetch_multi_instance_scene
from app.models.image import (
    ImageStyle, ImageTarget, ImageProvider,
    STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP,
    MAX_CHAR_REFS,
)
from app.models.transaction import TransactionType
from app.domains.media.services.prompt_gen_service import PromptGenService
from app.shared.ai_provenance import mark_images
from app.shared.media_storage import upload_bytes
from app.shared.multi_display_scene import update_multi_background
from app.shared.credit_engine import CreditEngine
from app.shared.monitor_service import MonitorService
from app.shared.background_image_pool import BackgroundImagePoolService
from app.models.monitor import RequestType

from google.genai import types
import replicate

logger = logging.getLogger(__name__)

settings = get_settings()

IMAGE_GEM_COST = 1
CHARACTER_CLOSEUP_GEM_COST = 1
SCENE_IMAGE_GEM_COST = 2
COVER_IMAGE_GEM_COST_MAX = 3
ANIMAGINE_WIDTH = 832
ANIMAGINE_HEIGHT = 1216

_UI_LANGUAGE_NATIONALITY = {"ko": "Korean", "en": "American", "ja": "Japanese", "zh": "Chinese"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


_EMOTION_MOOD_MAP = {"희": "happy", "노": "angry", "애": "sad", "락": "calm"}


# SD(Stable Diffusion) 계열만 키워드(태그) 프롬프트를 쓰고, 그 외 모델(FLUX/Imagen/GPT-Image 등)은
# 자연어 프롬프트를 쓴다. 모델 id 문자열로 계열을 판별 — animagine/sdxl은 SD 계열, 나머지는 별도 계열.
_SD_FAMILY_KEYS = {"animagine", "sdxl"}


def _classify_model_family(model_id: str) -> str:
    ml = (model_id or "").lower()
    if "animagine" in ml:
        return "animagine"
    if "flux" in ml:
        return "flux"
    if "imagen" in ml:
        return "imagen"
    if "gpt-image" in ml:
        return "gpt_image"
    return "sdxl"


def _fal_payload(
    model_id: str, prompt: str, w: int, h: int, is_adult: bool,
    quality: str | None = None, negative_prompt: str = "",
) -> dict:
    """fal.ai txt2img 요청 바디. gpt-image(OpenAI, 예: openai/gpt-image-2)는 diffusion 모델이
    아니라 num_inference_steps/enable_safety_checker를 받지 않으므로 별도 파라미터를 쓴다.
    quality="low"면 저화질 생성 (gpt-image는 quality 필드, 일반 diffusion은 스텝 축소).
    배경 전용 flux-general은 배제 프롬프트 효력을 위해 28스텝을 유지한다."""
    if _classify_model_family(model_id) == "gpt_image":
        return {
            "prompt": prompt,
            "image_size": {"width": w, "height": h},
            "quality": quality or "medium",
        }
    payload = {
        "prompt": prompt,
        "image_size": {"width": w, "height": h},
        "num_inference_steps": 18 if quality == "low" else 28,
        "enable_safety_checker": not is_adult,
    }
    # flux/dev에는 negative_prompt가 없다. 배경 전용 flux-general에서만 지원한다.
    if model_id == "fal-ai/flux-general":
        payload["num_inference_steps"] = 28
        if negative_prompt:
            payload["negative_prompt"] = negative_prompt
    return payload


def _dominant_mood(emotion: dict) -> str:
    if not emotion or not isinstance(emotion, dict):
        return ""
    try:
        dominant = max(emotion, key=lambda k: emotion.get(k) or 0)
        return _EMOTION_MOOD_MAP.get(dominant, "")
    except Exception:
        return ""


def handle_generation_failure(
    db: Client, credit: CreditEngine, uid: str, content_id: str, e: Exception,
    refund_amount: int, refund_tx_type, fail_label: str,
) -> None:
    """이미지/동영상 생성 실패 처리: safety 위반 시 로그 기록, 보석 환불 후 raise.
    code/params를 보존해 re-raise한다(이전에는 새 ValueError로 감싸며 유실했음)."""
    from app.shared.vertex_ai_service import ContentSafetyError

    if isinstance(e, ContentSafetyError):
        pub_doc = db.collection("contents_public").document(content_id).get()
        is_adult = bool((pub_doc.to_dict() or {}).get("is_adult", False)) if pub_doc.exists else False
        logger.warning(f"{fail_label} blocked by safety filter (uid={uid}, content_id={content_id}, is_adult={is_adult})")
        code = "SAFETY_POLICY_REJECTED" if e.is_violation else (getattr(e, "code", None) or "GENERATION_FAILED")
    else:
        logger.error(f"{fail_label} failed: {e}", exc_info=True)
        code = getattr(e, "code", None) or "GENERATION_FAILED"
    params = getattr(e, "params", {}) if code == getattr(e, "code", None) else {}

    from app.shared.credit_guard import refund_credit
    refund_credit(credit, uid, refund_amount, "gem", refund_tx_type, content_id=content_id)
    raise AppError(code, **params)


class ImageGenService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)
        self.prompt_gen = PromptGenService()
        self.monitor = MonitorService(db)
        self.bg_pool = BackgroundImagePoolService(db)

    async def _assert_prompt_moderation(
        self, uid: str, content_id: str, prompt: str, is_adult: bool,
    ) -> None:
        """NSFW(성인) 비허용 생성만 모더레이션을 거친다 — 통과해야 보석 차감과
        AI 호출로 진행한다(차단 시 과금 전이므로 환불할 것이 없다).
        NSFW 허용(is_adult=True)은 모더레이션을 건너뛰고 AI 모델 자체 안전
        필터(사진 안전가이드라인)에 맡긴다 — 그 경우 모델이 거부해도 이미 AI
        호출 비용이 발생하므로 환불되지 않는다(호출부 UI에서 사전 안내)."""
        if is_adult:
            return
        from app.shared.moderation_service import check_text
        mod = await check_text(self.db, uid, "content_context", prompt, is_adult=False, content_id=content_id)
        if not mod.allowed:
            raise AppError("CONTENT_MODERATION_BLOCKED", categories=mod.categories)
        if mod.error:
            raise AppError("MODERATION_UNAVAILABLE")

    # ── 캐릭터 이미지 (creator dashboard, 1보석) ─────────
    async def generate_character(
        self,
        uid: str,
        content_id: str,
        style: ImageStyle,
        character_id: str,
    ) -> dict:

        self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)

        is_adult = self._get_is_adult(content_id)
        positive, negative = await self._build_prompt(
            content_id, ImageTarget.CHARACTER, character_id, style, uid=uid,
        )
        await self._assert_prompt_moderation(uid, content_id, positive, is_adult)

        tx = self.credit.apply_gem(
            uid=uid,
            amount=-IMAGE_GEM_COST,
            rate=0,
            tx_type=TransactionType.IMAGE_GEN,
            content_id=content_id,
        )
        gem_balance = tx["balance_after"]

        try:
            logger.debug("[prompt] character image: %s", positive)
            raw_url = await self._call_provider(positive, negative, ImageTarget.CHARACTER, style, is_adult=is_adult)
            webp_bytes = await self._load_from_url(raw_url)
            gs_url = await self._save_to_storage(webp_bytes, uid, content_id, ImageTarget.CHARACTER)

            try:
                self._expire_previous_in_use(uid, "character", content_id, character_id or "")
                await self._save_media_metadata(
                    uid=uid,
                    media_type="character",
                    url=gs_url,
                    scene_id="",
                    content_id=content_id,
                    character_id=character_id or "",
                    in_use=True,
                )
            except Exception as _me:
                logger.warning(f"Failed to save character image to media library: {_me}")

            if character_id:
                try:
                    priv_doc = self.db.collection("contents_private").document(content_id).get()
                    if priv_doc.exists:
                        characters = (priv_doc.to_dict() or {}).get("characters", [])
                        for char in characters:
                            if char.get("character_id") == character_id:
                                static = char.setdefault("static", {})
                                static["base_image_url"] = gs_url
                                # 전신 이미지가 바뀌면 그걸 참조로 생성됐던 클로즈업은 더 이상
                                # 일치하지 않으므로 함께 무효화한다 (전신·클로즈업은 세트로 움직임).
                                static["closeup_image_url"] = ""
                                break
                        self.db.collection("contents_private").document(content_id).update({"characters": characters})
                        mark_images(self.db, content_id)
                except Exception as _ue:
                    logger.warning(f"Failed to update character base_image_url: {_ue}")

            logger.info(f"Character image generated: {gs_url}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {
                "image_url": gs_url,
                "gem_spent": IMAGE_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
            }

        except Exception as e:
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            handle_generation_failure(
                self.db, self.credit, uid, content_id, e,
                refund_amount=IMAGE_GEM_COST, refund_tx_type=TransactionType.IMAGE_GEN_REFUND,
                fail_label="Character image generation",
            )

    # ── 캐릭터 클로즈업(버스트샷) 이미지 생성 (전신 이미지 img2img 참조, 스타일 입력 없이 원본 유지, 1보석) ──
    async def generate_character_closeup(
        self,
        uid: str,
        content_id: str,
        character_id: str,
    ) -> dict:
        style = ImageStyle.ANIME  # 스타일 입력을 받지 않음: 원본 이미지 스타일 유지가 목적이라 값 자체는 라우팅용으로만 사용
        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        priv_data = priv_doc.to_dict() or {}
        char = next(
            (c for c in priv_data.get("characters", []) if c.get("character_id") == character_id),
            None,
        )
        if not char:
            raise AppError("CHARACTER_NOT_FOUND")
        static = char.get("static") or {}
        base_image_url = static.get("base_image_url")
        if not base_image_url:
            raise AppError("FULL_BODY_IMAGE_REQUIRED")

        self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)

        is_adult = self._get_is_adult(content_id)
        positive, negative = await self.prompt_gen.character_closeup_prompt(
            static, is_adult=is_adult,
        )
        await self._assert_prompt_moderation(uid, content_id, positive, is_adult)

        tx = self.credit.apply_gem(
            uid=uid,
            amount=-CHARACTER_CLOSEUP_GEM_COST,
            rate=0,
            tx_type=TransactionType.CHARACTER_CLOSEUP_GEN,
            content_id=content_id,
        )
        gem_balance = tx["balance_after"]

        try:
            logger.debug("[prompt] character closeup image: %s", positive)
            raw_url = await self._call_provider(
                positive, negative, ImageTarget.CLOSEUP, style,
                ref_urls=[base_image_url], is_adult=is_adult,
            )
            webp_bytes = await self._load_from_url(raw_url)
            gs_url = await self._save_to_storage(webp_bytes, uid, content_id, ImageTarget.CHARACTER)

            try:
                paired_media_id = self._find_in_use_media_id(uid, "character", content_id, character_id)
                self._expire_previous_in_use(uid, "character_closeup", content_id, character_id or "")
                await self._save_media_metadata(
                    uid=uid,
                    media_type="character_closeup",
                    url=gs_url,
                    scene_id="",
                    content_id=content_id,
                    character_id=character_id or "",
                    in_use=True,
                    paired_media_id=paired_media_id or "",
                )
            except Exception as _me:
                logger.warning(f"Failed to save character closeup image to media library: {_me}")

            try:
                characters = priv_data.get("characters", [])
                for c in characters:
                    if c.get("character_id") == character_id:
                        c.setdefault("static", {})["closeup_image_url"] = gs_url
                        break
                self.db.collection("contents_private").document(content_id).update({"characters": characters})
                mark_images(self.db, content_id)
            except Exception as _ue:
                logger.warning(f"Failed to update character closeup_image_url: {_ue}")

            logger.info(f"Character closeup image generated: {gs_url}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {
                "image_url": gs_url,
                "gem_spent": CHARACTER_CLOSEUP_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
            }

        except Exception as e:
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            handle_generation_failure(
                self.db, self.credit, uid, content_id, e,
                refund_amount=CHARACTER_CLOSEUP_GEM_COST, refund_tx_type=TransactionType.CHARACTER_CLOSEUP_GEN_REFUND,
                fail_label="Character closeup image generation",
            )

    # ── 표지 이미지 생성 (content creation, 1~3보석: 캐릭터 참조 0명 1보석/1명 2보석/2명 이상 3보석) ──
    async def generate_cover(
        self,
        uid: str,
        content_id: str,
        character_ids: list[str],
        style: ImageStyle = ImageStyle.ANIME,
    ) -> dict:
        """
        콘텐츠 표지 이미지 생성.
        character_ids 있으면 캐릭터 외형 설명 반영, 없으면 배경/분위기 위주 프롬프트.
        생성 후 contents_public.thumbnail_url 갱신.
        """
        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        priv_data = priv_doc.to_dict() or {}

        char_map = {c.get("character_id"): c for c in priv_data.get("characters", [])}
        selected = [char_map[cid] for cid in character_ids[:MAX_CHAR_REFS] if cid in char_map]
        chars_static = [c.get("static", {}) for c in selected]
        ref_urls: list[str] = [
            s.get("base_image_url") for s in chars_static if s.get("base_image_url")
        ][:MAX_CHAR_REFS]

        gem_cost = min(len(ref_urls) + 1, COVER_IMAGE_GEM_COST_MAX)

        self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)

        pub_doc = self.db.collection("contents_public").document(content_id).get()
        pub_data = pub_doc.to_dict() if pub_doc.exists else {}
        is_adult = pub_data.get("is_adult", False)
        title = pub_data.get("title", "")
        synopsis = priv_data.get("synopsis", "") or pub_data.get("synopsis", "")

        positive, negative = await self.prompt_gen.cover_prompt(
            title, synopsis, chars_static, style,
            is_adult=is_adult,
            era=self._get_era(content_id),
        )
        await self._assert_prompt_moderation(uid, content_id, positive, is_adult)

        tx = self.credit.apply_gem(
            uid=uid,
            amount=-gem_cost,
            rate=0,
            tx_type=TransactionType.COVER_GEN,
            content_id=content_id,
        )
        gem_balance = tx["balance_after"]

        try:
            raw_url = await self._call_provider(positive, negative, ImageTarget.COVER, style, ref_urls=ref_urls, is_adult=is_adult)
            webp_bytes = await self._load_from_url(raw_url)
            gs_url = await self._save_to_storage(webp_bytes, uid, content_id, ImageTarget.COVER)

            self.db.collection("contents_public").document(content_id).update({"thumbnail_url": gs_url})
            mark_images(self.db, content_id)

            try:
                self._expire_previous_in_use(uid, "cover", content_id)
                await self._save_media_metadata(
                    uid=uid,
                    media_type="cover",
                    url=gs_url,
                    scene_id="",
                    content_id=content_id,
                    in_use=True,
                )
            except Exception as _me:
                logger.warning(f"Failed to save cover image to media library: {_me}")

            logger.info(f"Cover image generated: {gs_url}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {"thumbnail_url": gs_url, "gem_spent": gem_cost, "gem_balance": gem_balance}

        except Exception as e:
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            handle_generation_failure(
                self.db, self.credit, uid, content_id, e,
                refund_amount=gem_cost, refund_tx_type=TransactionType.COVER_GEN_REFUND,
                fail_label="Cover image generation",
            )

    # ── 장면 이미지 생성 (gameplay, 3보석) ────────────────
    async def _generate_image(
        self,
        uid: str,
        session_id: str,
        scene_id: str,
        style: ImageStyle,
        instance_id: str | None = None,
        party_id: str | None = None,
        reference_mode: str = "auto",
    ) -> dict:
        if instance_id and party_id:
            scene_data, content_id, layer2_state, session_data = fetch_multi_instance_scene(self.db, instance_id, party_id, uid=uid)
        else:
            scene_data, content_id, layer2_state, session_data = fetch_session_scene(self.db, session_id)

        game_language = session_data.get("game_language") or "ko"

        self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)

        is_adult = self._get_is_adult(content_id)
        char_states = layer2_state.get("char_states", {})
        all_chars_info = self._get_scene_chars_info(content_id, scene_data, char_states)
        # background 위치(배경 인물)는 장면 이미지 프롬프트에서 제외하고, 나머지 중 최대 4명만 사용
        chars_info = [c for c in all_chars_info if c.get("position") != "background"][:MAX_CHAR_REFS]
        # position에 front가 포함되면 클로즈업(버스트샷), 그 외(rear 등)는 전신샷을 참조로 사용
        from app.domains.media.services.model3d_references import character_references
        ref_urls, reference_model_ids = await character_references(
            self.db, content_id, chars_info, reference_mode)
        if reference_model_ids and self._resolve_provider(ImageTarget.SCENE) not in ("fal", "replicate", "sdwebui"):
            raise AppError("MODEL3D_REFERENCE_PROVIDER_UNSUPPORTED")
        positive, negative = await self.prompt_gen.scene_prompt(
            scene_data, chars_info, style,
            is_adult=is_adult,
            era=self._get_era(content_id),
            world_state=layer2_state.get("world_state", {}),
            nationality=_UI_LANGUAGE_NATIONALITY.get(game_language, "Korean"),
        )
        await self._assert_prompt_moderation(uid, content_id, positive, is_adult)

        tx = self.credit.apply_gem(
            uid=uid,
            amount=-SCENE_IMAGE_GEM_COST,
            rate=0,
            tx_type=TransactionType.SCENE_IMAGE_GEN,
            content_id=content_id,
        )
        gem_balance = tx["balance_after"]

        try:
            raw_url = await self._call_provider(positive, negative, ImageTarget.SCENE, style, ref_urls=ref_urls, is_adult=is_adult)
            webp_bytes = await self._load_from_url(raw_url)
            gs_url = await self._save_to_storage(webp_bytes, uid, content_id, ImageTarget.SCENE)

            media_id = await self._save_media_metadata(
                uid=uid,
                media_type="image",
                url=gs_url,
                scene_id=scene_id,
                content_id=content_id,
                reference_model_ids=reference_model_ids,
            )

            if instance_id and party_id:
                self._update_multi_background(instance_id, party_id, gs_url, uid=uid)
            else:
                try:
                    self.db.collection("gameSessions").document(session_id).update({
                        "current_scene.background_image_url": gs_url,
                        "display_scene.background_image_url": gs_url,
                    })
                except Exception as _se:
                    logger.warning(f"Failed to update session background_image_url: {_se}")

            logger.info(f"Scene image generated: {gs_url}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {
                "image_url": gs_url,
                "gem_spent": SCENE_IMAGE_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
                "media_id": media_id,
                "reference_model_ids": reference_model_ids,
            }

        except Exception as e:
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            handle_generation_failure(
                self.db, self.credit, uid, content_id, e,
                refund_amount=SCENE_IMAGE_GEM_COST, refund_tx_type=TransactionType.SCENE_IMAGE_GEN_REFUND,
                fail_label="Scene image generation",
            )

    def _update_multi_background(self, instance_id: str, party_id: str, image_url: str, uid: str = "") -> None:
        """장면 이미지 생성 결과를 요청 사용자의 display_scene에만 반영한다.

        **저장 위치는 game의 것이라 여기서 만들지 않는다.** 예전에는 party_service의
        private 경로 헬퍼를 건너와 불렀는데, 그러면 저장 구조가 두 도메인에 적혀 있게
        되고 game이 그것을 바꿔도 media는 모른다. 포트로 뒤집었다.
        """
        if not uid:
            return
        update_multi_background(self.db, instance_id, uid, image_url)

    # ── 멀티 배경 이미지 생성 (백엔드 자체 동작, 0 보석) ──────
    async def generate_pool_background(
        self,
        content_id: str,
        era: str,
        location: str,
        world_state: dict,
        style: ImageStyle,
        scene_data: dict | None = None,
        time_period: str = "day",
    ) -> Optional[str]:
        """멀티플레이 배경 이미지를 글로벌 풀에서 조회하거나 새로 생성한다.

        - 과금 없음 (사용자 요청이 아닌 백엔드 자체 동작)
        - 캐릭터 없는 순수 배경
        - (era, location, style, time_period) 키로 콘텐츠 무관 공용 캐시
        - 중복 생성 방지 (in_progress 가드)

        반환: 배경 이미지 URL (이미 생성 중이거나 실패 시 None)
        """
        # 풀 조회 (캐시 히트 시 즉시 반환)
        pooled_url = self.bg_pool.get_image_url(era, location, style, time_period)
        if pooled_url:
            return pooled_url

        # 중복 생성 방지: 다른 요청이 이미 생성 중이면 생성하지 않음
        if not self.bg_pool.mark_generating(era, location, style, time_period):
            return None

        try:
            background_description = str((scene_data or {}).get("background_description") or "").strip()[:700]
            if background_description:
                # 검증된 장소 묘사는 장면용 LLM이 재해석하지 않도록 원문을 우선한다.
                positive = (
                    f"Environment-only {style.value} illustration of {location} in {era}. "
                    f"{background_description} "
                    "The described place is the main subject. Empty environment, no people, "
                    "no lettering, no signage, no modern objects."
                )
                negative = STYLE_NEGATIVE_MAP.get(style, "")
            else:
                positive, negative = await self.prompt_gen.scene_prompt(
                    scene_data or {}, [], style,
                    is_adult=self._get_is_adult(content_id),
                    era=era,
                    world_state=world_state,
                )
                positive += f" Environment-only view of {location} in {era}; no people or lettering."
            negative = ", ".join(filter(None, [
                negative, "people, person, characters, text, letters, writing, signs, "
                "modern traffic signs, power lines, satellite dishes",
            ]))
            # 재사용 배경 풀. flux-general은 배제 프롬프트 효력을 위해 28스텝 사용.
            raw_url = await self._call_provider(positive, negative, ImageTarget.BACKGROUND, style, ref_urls=[], is_adult=self._get_is_adult(content_id), quality="low")
            webp_bytes = await self._load_from_url(raw_url)
            gs_url = await self._save_to_storage(webp_bytes, "_pool", content_id, ImageTarget.SCENE)

            self.bg_pool.add_image_to_pool(era, location, style, gs_url, time_period)
            logger.info(f"Pool background generated: {era}/{location}/{style.value}/{time_period} -> {gs_url}")
            return gs_url
        except Exception as e:
            logger.error(f"Pool background generation failed: {e}")
            # 생성 중 플래그 해제 → 다음 시도가 막히지 않도록
            self.bg_pool.clear_generating(era, location, style, time_period)
            return None

    # ── 장면 프롬프트 빌드 ────────────────────────────────
    # ── 미디어 메타데이터 Firestore 저장 ─────────────────
    async def _save_media_metadata(
        self,
        uid: str,
        media_type: str,
        url: str,
        scene_id: str,
        content_id: str,
        expires_hours: int = 336,
        character_id: str = "",
        in_use: bool = False,
        paired_media_id: str = "",
        reference_model_ids: list[str] | None = None,
    ) -> str:
        """in_use=True이면 expires_at=None(만료 없음), False이면 expires_hours 후 만료.
        paired_media_id: 클로즈업 등 다른 미디어를 img2img 참조로 생성한 원본 미디어의 id (있으면 짝지어 표시)."""
        media_id = uuid.uuid4().hex
        now = _now()
        doc: dict = {
            "uid": uid,
            "type": media_type,
            "url": url,
            # 이 컬렉션에 들어오는 것은 전부 생성 서비스가 만든 것이다. 소속 자체가
            # 암묵적 증거이지만, 암묵적인 것은 표시의 근거가 못 된다 — 명시한다.
            "ai_generated": True,
            "scene_id": scene_id,
            "content_id": content_id,
            "character_id": character_id,
            "created_at": now,
            "expires_at": None if in_use else now + timedelta(hours=expires_hours),
        }
        if paired_media_id:
            doc["paired_media_id"] = paired_media_id
        if reference_model_ids:
            doc["reference_model_ids"] = reference_model_ids
        self.db.collection("media_library").document(media_id).set(doc)
        return media_id

    def _expire_previous_in_use(
        self,
        uid: str,
        media_type: str,
        content_id: str,
        character_id: str = "",
    ) -> None:
        """현재 사용 중(expires_at=None)인 동일 콘텐츠/캐릭터의 이전 이미지를 14일 후 만료로 전환."""
        query = (
            self.db.collection("media_library")
            .where(filter=FieldFilter("uid", "==", uid))
            .where(filter=FieldFilter("type", "==", media_type))
            .where(filter=FieldFilter("content_id", "==", content_id))
            .where(filter=FieldFilter("expires_at", "==", None))
        )
        if character_id:
            query = query.where(filter=FieldFilter("character_id", "==", character_id))
        deadline = _now() + timedelta(days=14)
        for doc in query.stream():
            doc.reference.update({"expires_at": deadline})

    def _find_in_use_media_id(
        self, uid: str, media_type: str, content_id: str, character_id: str = "",
    ) -> str | None:
        """현재 사용 중(expires_at=None)인 미디어의 id를 반환 (짝짓기용)."""
        query = (
            self.db.collection("media_library")
            .where(filter=FieldFilter("uid", "==", uid))
            .where(filter=FieldFilter("type", "==", media_type))
            .where(filter=FieldFilter("content_id", "==", content_id))
            .where(filter=FieldFilter("expires_at", "==", None))
        )
        if character_id:
            query = query.where(filter=FieldFilter("character_id", "==", character_id))
        docs = list(query.limit(1).stream())
        return docs[0].id if docs else None

    # ── 이전 이미지 적용 ──────────────────────────────────
    def apply_media(
        self, uid: str, media_id: str,
        content_id: str | None = None, target: str | None = None,
        character_id: str | None = None,
    ) -> dict:
        """media_library 항목을 콘텐츠에 적용.
        - cover: contents_public.thumbnail_url 갱신
        - character: characters[].static.base_image_url 갱신
        기존 사용 중 이미지는 24시간 만료로 전환, 이 항목은 expires_at=None으로 설정.

        content_id/target/character_id가 주어지면 미디어의 원본 대상이 아니라 해당
        '현재 편집 대상'에 적용한다(다른 콘텐츠/캐릭터 이미지 재사용). 이 경우 대상이
        소유하는 media_library 항목을 새로 등록한다.
        """
        doc_ref = self.db.collection("media_library").document(media_id)
        doc = doc_ref.get()
        if not doc.exists:
            raise AppError("MEDIA_NOT_FOUND")
        data = doc.to_dict() or {}

        url = data.get("url", "")
        src_type = data.get("type")
        eff_type = target or src_type
        eff_content = content_id or data.get("content_id", "")
        eff_char = (character_id or "") if eff_type in ("character", "character_closeup") else ""
        if not eff_content:
            raise AppError("CONTENT_ID_MISSING")

        pub_doc = self.db.collection("contents_public").document(eff_content).get()
        if not pub_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if (pub_doc.to_dict() or {}).get("author_uid") != uid:
            raise AppError("ACCESS_DENIED")

        if eff_type == "cover":
            self._expire_previous_in_use(uid, "cover", eff_content)
            self.db.collection("contents_public").document(eff_content).update({"thumbnail_url": url})

        elif eff_type == "character":
            if not eff_char:
                raise AppError("MEDIA_CHARACTER_ID_MISSING")
            self._expire_previous_in_use(uid, "character", eff_content, eff_char)
            priv_doc = self.db.collection("contents_private").document(eff_content).get()
            if not priv_doc.exists:
                raise AppError("CONTENT_NOT_FOUND")
            characters = (priv_doc.to_dict() or {}).get("characters", [])
            updated = False
            for char in characters:
                if char.get("character_id") == eff_char:
                    static = char.setdefault("static", {})
                    static["base_image_url"] = url
                    static["closeup_image_url"] = ""  # 전신 이미지가 바뀌면 클로즈업도 함께 무효화
                    updated = True
                    break
            if not updated:
                raise AppError("CHARACTER_NOT_FOUND")
            self.db.collection("contents_private").document(eff_content).update({"characters": characters})

        elif eff_type == "character_closeup":
            if not eff_char:
                raise AppError("MEDIA_CHARACTER_ID_MISSING")
            self._expire_previous_in_use(uid, "character_closeup", eff_content, eff_char)
            priv_doc = self.db.collection("contents_private").document(eff_content).get()
            if not priv_doc.exists:
                raise AppError("CONTENT_NOT_FOUND")
            characters = (priv_doc.to_dict() or {}).get("characters", [])
            updated = False
            for char in characters:
                if char.get("character_id") == eff_char:
                    static = char.setdefault("static", {})
                    static["closeup_image_url"] = url
                    updated = True
                    break
            if not updated:
                raise AppError("CHARACTER_NOT_FOUND")
            self.db.collection("contents_private").document(eff_content).update({"characters": characters})

        else:
            raise AppError("UNSUPPORTED_MEDIA_TYPE", media_type=eff_type)

        # 보관함의 그림을 **다른 콘텐츠에** 붙일 수 있다 — 그 콘텐츠도 이제 AI 이미지를
        # 갖는다. 세 갈래가 여기로 모이므로 표시도 여기 한 번만 한다.
        mark_images(self.db, eff_content)

        # 소스와 동일 대상이면 해당 항목을 사용 중으로, 다른 대상이면 대상 소유 항목 신규 등록
        same_target = (
            eff_type == src_type
            and eff_content == data.get("content_id", "")
            and eff_char == ((data.get("character_id", "") if eff_type in ("character", "character_closeup") else ""))
        )
        if same_target:
            doc_ref.update({"expires_at": None})
        else:
            self.db.collection("media_library").document(uuid.uuid4().hex).set({
                "uid": uid,
                "type": eff_type,
                "url": url,
                "scene_id": "",
                "content_id": eff_content,
                "character_id": eff_char,
                "created_at": _now(),
                "expires_at": None,
            })
        return {"media_id": media_id, "type": eff_type, "url": url}

    def clear_content_image(
        self, uid: str, content_id: str, target: str, character_id: str = "",
    ) -> dict:
        """커버/캐릭터 이미지를 '없음'으로 설정(필드를 빈 값으로 초기화).
        사용 중이던 이미지는 24시간 만료로 전환한다.
        """
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        if not pub_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if (pub_doc.to_dict() or {}).get("author_uid") != uid:
            raise AppError("ACCESS_DENIED")

        if target == "cover":
            self._expire_previous_in_use(uid, "cover", content_id)
            self.db.collection("contents_public").document(content_id).update({"thumbnail_url": ""})

        elif target == "character":
            if not character_id:
                raise AppError("MEDIA_CHARACTER_ID_MISSING")
            self._expire_previous_in_use(uid, "character", content_id, character_id)
            priv_doc = self.db.collection("contents_private").document(content_id).get()
            if not priv_doc.exists:
                raise AppError("CONTENT_NOT_FOUND")
            characters = (priv_doc.to_dict() or {}).get("characters", [])
            updated = False
            for char in characters:
                if char.get("character_id") == character_id:
                    static = char.setdefault("static", {})
                    static["base_image_url"] = ""
                    static["closeup_image_url"] = ""  # 전신 이미지가 없어지면 클로즈업도 함께 무효화
                    updated = True
                    break
            if not updated:
                raise AppError("CHARACTER_NOT_FOUND")
            self.db.collection("contents_private").document(content_id).update({"characters": characters})

        elif target == "character_closeup":
            if not character_id:
                raise AppError("MEDIA_CHARACTER_ID_MISSING")
            self._expire_previous_in_use(uid, "character_closeup", content_id, character_id)
            priv_doc = self.db.collection("contents_private").document(content_id).get()
            if not priv_doc.exists:
                raise AppError("CONTENT_NOT_FOUND")
            characters = (priv_doc.to_dict() or {}).get("characters", [])
            updated = False
            for char in characters:
                if char.get("character_id") == character_id:
                    static = char.setdefault("static", {})
                    static["closeup_image_url"] = ""
                    updated = True
                    break
            if not updated:
                raise AppError("CHARACTER_NOT_FOUND")
            self.db.collection("contents_private").document(content_id).update({"characters": characters})

        else:
            raise AppError("UNKNOWN_TARGET", target=target)

        return {"content_id": content_id, "target": target, "url": ""}

    # ── 프롬프트 빌드 (캐릭터/배경) ───────────────────────────
    async def _build_prompt(
        self,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
        uid: str = "",
    ) -> tuple[str, str]:
        priv_doc = self.db.collection("contents_private").document(content_id).get()
        if not priv_doc.exists:
            raise AppError("CONTENT_NOT_FOUND")
        priv_data = priv_doc.to_dict() or {}

        if not character_id:
            raise AppError("CHARACTER_ID_REQUIRED")
        char = next(
            (c for c in priv_data.get("characters", []) if c.get("character_id") == character_id),
            None,
        )
        if not char:
            raise AppError("CHARACTER_NOT_FOUND")
        ch = char.get("static") or {}
        era = priv_data.get("background", {}).get("era", "")
        provider = self._resolve_provider(target)
        model_id = self._resolve_model_id(provider, target, style)
        use_natural_language = self._uses_natural_language_prompt(provider, model_id)
        return await self.prompt_gen.character_prompt(
            ch, style, era=era, use_natural_language=use_natural_language, is_adult=self._get_is_adult(content_id),
            nationality=self._get_nationality(uid) if uid else "",
        )

    def _get_is_adult(self, content_id: str) -> bool:
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        return bool((pub_doc.to_dict() or {}).get("is_adult", False)) if pub_doc.exists else False

    def _get_era(self, content_id: str) -> str:
        try:
            doc = self.db.collection("contents_private").document(content_id).get()
            return (doc.to_dict() or {}).get("background", {}).get("era", "") if doc.exists else ""
        except Exception:
            return ""

    def _get_nationality(self, uid: str) -> str:
        """캐릭터에 인종/국적(race)이 명시되지 않았을 때 기본값으로 쓸 UI 언어 기반 국적."""
        try:
            user_doc = self.db.collection("users").document(uid).get()
            ui_language = (user_doc.to_dict() or {}).get("ui_language", "ko") if user_doc.exists else "ko"
        except Exception:
            ui_language = "ko"
        return _UI_LANGUAGE_NATIONALITY.get(ui_language, "Korean")

    # ── 스타일별 모델 선택 ───────────────────────────────
    def _get_model_for_style(self, style: ImageStyle) -> str:
        mapping = {
            ImageStyle.ANIME:          settings.image_model_anime,
            ImageStyle.WEBTOON:        settings.image_model_webtoon,
            ImageStyle.SEMI_REALISTIC: settings.image_model_semi_realistic,
            ImageStyle.REALISTIC:      settings.image_model_realistic,
            ImageStyle.COMICS:         settings.image_model_comics,
            ImageStyle.DIORAMA:        settings.image_model_diorama,
            ImageStyle.PIXEL_ART:      settings.image_model_pixel_art,
            ImageStyle.GAME_CG:        settings.image_model_game_cg,
        }
        return mapping.get(style)

    # ── 이미지 제공자 라우팅 ─────────────────────────────
    def _resolve_provider(self, target: ImageTarget) -> str:
        """타입별 환경변수 우선, 없으면 공통 IMAGE_PROVIDER 사용."""
        specific = {
            ImageTarget.CHARACTER:  settings.image_provider_character,
            ImageTarget.COVER:      settings.image_provider_cover,
            ImageTarget.SCENE:      settings.image_provider_scene,
            ImageTarget.CLOSEUP:    settings.image_provider_closeup,
            ImageTarget.BACKGROUND: settings.image_provider_background,
        }.get(target)
        return specific or settings.image_provider or ""

    def _resolve_model_id(self, provider: str, target: ImageTarget, style: ImageStyle) -> str:
        """target/style/provider에 실제로 쓰일 모델 id. 프롬프트 언어 판단과 실제 호출 양쪽에서 공용으로 쓴다."""
        if provider == ImageProvider.REPLICATE.value:
            return (
                settings.image_model_background
                if target == ImageTarget.BACKGROUND and settings.image_model_background
                else settings.image_model_cover
                if target == ImageTarget.COVER and settings.image_model_cover
                else self._get_model_for_style(style)
            ) or ""
        if provider == ImageProvider.FAL.value:
            return (
                settings.fal_model_id_background
                if target == ImageTarget.BACKGROUND and settings.fal_model_id_background
                else settings.fal_model_id_cover
                if target == ImageTarget.COVER and settings.fal_model_id_cover
                else settings.fal_model_id
            )
        return ""

    def _uses_natural_language_prompt(self, provider: str, model_id: str) -> bool:
        """SD(Stable Diffusion) 계열 모델만 키워드 프롬프트를 쓰고, 그 외(FLUX/Imagen/GPT-Image 등)는
        자연어 프롬프트를 쓴다. sdwebui는 항상 SD 체크포인트를 구동하므로 키워드 프롬프트 고정,
        vertex는 항상 Imagen이므로 자연어 프롬프트 고정."""
        if provider == ImageProvider.VERTEX.value:
            return True
        if provider == ImageProvider.SDWEBUI.value:
            return False
        return _classify_model_family(model_id) not in _SD_FAMILY_KEYS

    async def _call_provider(
        self,
        positive: str,
        negative: str,
        target: ImageTarget,
        style: ImageStyle = ImageStyle.ANIME,
        ref_urls: list[str] | None = None,
        is_adult: bool = False,
        quality: str | None = None,
    ) -> str:
        provider = self._resolve_provider(target)
        w = ANIMAGINE_WIDTH
        h = ANIMAGINE_HEIGHT

        if self_model_requested() and settings.self_image_url:
            try:
                return await self._call_self_image(positive, negative, w, h)
            except SelfModelUnavailable as e:
                logger.warning(f"Self image model unavailable, falling back: {e}")

        if ref_urls:
            if provider == "sdwebui":
                return await self._call_sd_webui_img2img(positive, negative, w, h, ref_urls, style)
            elif provider == "replicate":
                return await self._call_replicate_img2img(positive, negative, w, h, ref_urls, style, target=target)
            elif provider == "fal":
                return await self._call_fal_img2img(positive, w, h, ref_urls, target=target)
            # elif provider == "vertex":
            #     return await self._call_vertex_imagen_img2img(positive, w, h, ref_urls)
            # ref_urls 미지원 provider는 아래 txt2img 흐름으로 fall-through

        if provider == "sdwebui":
            return await self._call_sd_webui(positive, negative, w, h, style, target=target)
        elif provider == "replicate":
            return await self._call_replicate(positive, negative, w, h, style, target=target, quality=quality)
        elif provider == "huggingface":
            return await self._call_huggingface(positive, negative, w, h, style, target=target)
        elif provider == "fal":
            return await self._call_fal(positive, w, h, style, is_adult=is_adult, target=target, quality=quality, negative_prompt=negative)
        elif provider == "vertex":
            # Vertex Imagen은 quality 단계 파라미터가 없음 (기본 1K 생성)
            vertex_prompt = positive
            if target == ImageTarget.BACKGROUND and negative:
                vertex_prompt += f" Avoid these visual elements: {negative}."
            return await self._call_vertex_imagen(vertex_prompt, w, h, target=target)
        else:
            raise ValueError(f"Unknown image provider: {provider}")

    async def _call_self_image(self, positive: str, negative: str, w: int, h: int) -> str:
        """자체 이미지(PC의 SD WebUI, SDXL). 참조 이미지(ref_urls)는 쓰지 않고 txt2img로 그린다."""
        payload: dict = {
            "prompt": positive,
            "negative_prompt": negative,
            "width": int(w), "height": int(h),
            "steps": 25, "cfg_scale": 6.0,
            "sampler_name": "DPM++ 2M", "scheduler": "Karras",
        }
        if settings.self_image_checkpoint:
            payload["override_settings"] = {"sd_model_checkpoint": settings.self_image_checkpoint}
        return await sd_generate(payload)

    # ── img2img (IP-Adapter + OpenPose) ──────────────────

    async def _url_to_base64(self, url: str) -> str:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return base64.b64encode(resp.content).decode()

    def _sdwebui_checkpoint(self, style: ImageStyle) -> str | None:
        return {
            ImageStyle.ANIME:          settings.sdwebui_model_anime,
            ImageStyle.WEBTOON:        settings.sdwebui_model_webtoon,
            ImageStyle.SEMI_REALISTIC: settings.sdwebui_model_semi_realistic,
            ImageStyle.REALISTIC:      settings.sdwebui_model_realistic,
            ImageStyle.COMICS:         settings.sdwebui_model_comics,
            ImageStyle.DIORAMA:        settings.sdwebui_model_diorama,
            ImageStyle.PIXEL_ART:      settings.sdwebui_model_pixel_art,
            ImageStyle.GAME_CG:        settings.sdwebui_model_game_cg,
        }.get(style)

    async def _call_sd_webui_img2img(
        self, positive: str, negative: str, w: int, h: int, ref_urls: list[str],
        style: ImageStyle = ImageStyle.ANIME,
    ) -> str:
        ref_b64_list = [await self._url_to_base64(url) for url in ref_urls]
        cn_args = []
        if settings.sdwebui_openpose_model:
            cn_args.append({
                "enabled": True, "image": ref_b64_list[0],
                "model": settings.sdwebui_openpose_model,
                "module": "openpose_full", "weight": 0.8,
                "resize_mode": "Just Resize",
            })
        if settings.sdwebui_ip_adapter_model:
            # 캐릭터 수만큼 IP-Adapter 유닛을 추가해 각 참조 이미지를 반영한다.
            for ref_b64 in ref_b64_list:
                cn_args.append({
                    "enabled": True, "image": ref_b64,
                    "model": settings.sdwebui_ip_adapter_model,
                    "module": "ip-adapter", "weight": 0.7,
                    "resize_mode": "Just Resize",
                })
        payload: dict = {
            "init_images": [ref_b64_list[0]],
            "denoising_strength": 0.75,
            "prompt": positive,
            "negative_prompt": negative,
            "width": int(w), "height": int(h),
            "steps": 20, "cfg_scale": 7.0,
            "sampler_name": "DPM++ 2M Karras",
        }
        checkpoint = self._sdwebui_checkpoint(style)
        if checkpoint:
            payload["override_settings"] = {"sd_model_checkpoint": checkpoint}
        if cn_args:
            payload["alwayson_scripts"] = {"controlnet": {"args": cn_args}}

        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"{settings.local_api_url}/sdapi/v1/img2img", json=payload
            )
            resp.raise_for_status()
            image_base64 = resp.json()["images"][0]
            return f"data:image/png;base64,{image_base64}"

    async def _call_replicate_img2img(
        self, positive: str, negative: str, w: int, h: int, ref_urls: list[str], style: ImageStyle = ImageStyle.ANIME,
        target: ImageTarget = ImageTarget.SCENE,
    ) -> str:
        if not settings.replicate_api_token:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        if len(ref_urls) > 1:
            model = settings.replicate_img2img_model_multi or settings.replicate_img2img_model
            input_data = {"prompt": positive, "input_images": ref_urls}
        else:
            model = (
                settings.replicate_img2img_model_closeup
                if target == ImageTarget.CLOSEUP and settings.replicate_img2img_model_closeup
                else settings.replicate_img2img_model_single
            )
            input_data = {"prompt": positive, "input_image": ref_urls[0], "num_inference_steps": 28}
        try:
            client = replicate.Client(api_token=settings.replicate_api_token)
            output = client.run(
                model,
                input=input_data,
            )
            result = str(output[0]) if isinstance(output, list) else str(output)
            if not result.startswith("http"):
                raise ValueError(f"Invalid Replicate output: {result}")
            return result
        except Exception as e:
            logger.exception("Replicate img2img failed")
            raise ValueError(f"Replicate img2img error: {e}")

    async def _call_fal_img2img(
        self, positive: str, w: int, h: int, ref_urls: list[str], target: ImageTarget = ImageTarget.SCENE
    ) -> str:
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        if len(ref_urls) > 1:
            model = settings.fal_img2img_model_multi or settings.fal_img2img_model
            payload = {"prompt": positive, "image_urls": ref_urls, "safety_tolerance": 6}
        else:
            model = (
                settings.fal_img2img_model_closeup
                if target == ImageTarget.CLOSEUP and settings.fal_img2img_model_closeup
                else settings.fal_img2img_model_single
            )
            payload = {
                "prompt": positive,
                "image_url": ref_urls[0],
                "num_inference_steps": 28,
                "enable_safety_checker": False,
            }
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"https://fal.run/{model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()["images"][0]["url"]

    # ── 장면 캐릭터 정보 조회 ─────────────────────────────

    def _get_scene_chars_info(
        self, content_id: str, scene_data: dict, char_states: dict | None = None
    ) -> list[dict]:
        """장면 등장 캐릭터의 static 정보 + 현재 상태(outfit/appearance/hair/mood) 반환.

        우선순위:
        - outfit:     scene.current_state.outfit > static.initial_outfit
        - appearance: scene.current_state.appearance > static.appearance
        - hair:       static.initial_hair
        - mood:       scene.current_state.mood > char_states.emotion 최대값
        """
        try:
            return self._get_scene_chars_info_inner(content_id, scene_data, char_states)
        except Exception as e:
            logger.warning(f"_get_scene_chars_info failed, returning empty: {e}")
            return []

    def _get_scene_chars_info_inner(
        self, content_id: str, scene_data: dict, char_states: dict | None = None
    ) -> list[dict]:
        chars_on_scene = (
            scene_data.get("charactersOnScene")
            or scene_data.get("characters_on_scene")
            or []
        )
        scene_cs_map: dict[str, dict] = {
            (c.get("characterId") or c.get("character_id", "")): (c.get("current_state") or {})
            for c in chars_on_scene if isinstance(c, dict)
            if c.get("characterId") or c.get("character_id")
        }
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

        result = []
        for cid in char_ids:
            if cid not in char_map:
                continue
            info = dict(char_map[cid])
            info["character_id"] = cid  # 장면 dialogue의 행동(action) 매칭용
            scene_cs = scene_cs_map.get(cid, {})
            dyn = (char_states or {}).get(cid, {})

            # outfit: scene current_state > static.initial_outfit
            outfit = scene_cs.get("outfit") or info.get("initial_outfit", "")
            if outfit:
                info["outfit"] = outfit
                info.pop("initial_outfit", None)

            # appearance: scene current_state > static.appearance
            appearance = scene_cs.get("appearance") or info.get("appearance", "")
            if appearance:
                info["appearance"] = appearance

            # hair: static.initial_hair
            hair = info.get("initial_hair", "")
            if hair:
                info["hair"] = hair
                info.pop("initial_hair", None)

            # mood: scene current_state > char_states.emotion 최대값
            mood = scene_cs.get("mood") or _dominant_mood(dyn.get("emotion") or {})
            if mood:
                info["mood"] = mood

            # position: scene current_state (left/center/right + front/rear, 또는 background)
            position = scene_cs.get("position", "")
            if position:
                info["position"] = position

            result.append(info)
        return result

    # ── txt2img 제공자 ────────────────────────────────────

    async def _call_sd_webui(
        self, positive: str, negative: str, w: int, h: int,
        style: ImageStyle = ImageStyle.ANIME, target: ImageTarget = ImageTarget.SCENE,
    ) -> str:

        async with httpx.AsyncClient(timeout=60) as client:
            payload: dict = {
                "prompt": positive,
                "negative_prompt": negative,
                "width": int(w),
                "height": int(h),
                "steps": 20,
                "cfg_scale": 7.0,
                "sampler_name": "DPM++ 2M Karras",
            }
            checkpoint = (
                settings.sdwebui_model_background
                if target == ImageTarget.BACKGROUND and settings.sdwebui_model_background
                else settings.sdwebui_model_cover
                if target == ImageTarget.COVER and settings.sdwebui_model_cover
                else self._sdwebui_checkpoint(style)
            )
            if checkpoint:
                payload["override_settings"] = {"sd_model_checkpoint": checkpoint}
            resp = await client.post(
                f"{settings.local_api_url}/sdapi/v1/txt2img",
                json=payload,
            )
            if resp.status_code != 200:
                logger.error(f"SD WebUI Error: {resp.text}")
            resp.raise_for_status()
            data = resp.json()
            image_base64 = data["images"][0]
            return f"data:image/png;base64,{image_base64}"

    async def _call_replicate(
        self,
        positive: str,
        negative: str,
        w: int,
        h: int,
        style: ImageStyle = ImageStyle.ANIME,
        target: ImageTarget = ImageTarget.SCENE,
        quality: str | None = None,
    ) -> str:
        if not settings.replicate_api_token:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        model_id = self._resolve_model_id(ImageProvider.REPLICATE.value, target, style)
        MODEL_CONFIGS = {
            "animagine": {
                "negative_prompt": True,
                "size": "wh",
                "num_inference_steps": 28,
                "guidance_scale": 7.0,
            },
            "sdxl": {
                "negative_prompt": True,
                "size": "wh",
                "num_inference_steps": 28,
                "guidance_scale": 7.0,
            },
            "flux": {
                "negative_prompt": False,
                "size": "aspect_ratio",
                "num_inference_steps": 28,
            },
            "imagen": {
                "negative_prompt": False,
                "size": "aspect_ratio",
            },
            "gpt_image": {
                "negative_prompt": False,
                "size": "gpt",
                "quality": "medium",
            },
        }

        model_key = _classify_model_family(model_id)
        config = MODEL_CONFIGS[model_key]

        # 저화질 요청: gpt-image는 quality 필드, diffusion 계열은 스텝 축소
        if quality == "low":
            if "quality" in config:
                config = {**config, "quality": "low"}
            elif "num_inference_steps" in config:
                config = {**config, "num_inference_steps": 18}

        input_data: dict = {"prompt": positive}

        if config["negative_prompt"]:
            input_data["negative_prompt"] = negative

        if config["size"] == "wh":
            input_data["width"] = int(w)
            input_data["height"] = int(h)
        elif config["size"] == "aspect_ratio":
            input_data["aspect_ratio"] = "9:16"
        elif config["size"] == "gpt":
            input_data["size"] = "1024x1536"

        if "num_inference_steps" in config:
            input_data["num_inference_steps"] = config["num_inference_steps"]

        if "guidance_scale" in config:
            input_data["guidance_scale"] = config["guidance_scale"]

        if "quality" in config:
            input_data["quality"] = config["quality"]

        try:
            client = replicate.Client(api_token=settings.replicate_api_token)
            output = client.run(
                model_id,
                input=input_data,
            )
            
            if isinstance(output, list):
                if not output:
                    raise AppError("GENERATION_FAILED")
                return str(output[0])
            result = str(output)
            if not result.startswith("http"):
                raise ValueError(f"Invalid Replicate output: {result}")
            return result
        except Exception as e:
            logger.exception("Replicate generation failed")
            raise ValueError(f"Replicate error: {str(e)}")

    async def _call_fal(
        self, prompt: str, w: int, h: int, style: ImageStyle = ImageStyle.ANIME, is_adult: bool = False,
        target: ImageTarget = ImageTarget.SCENE, quality: str | None = None,
        negative_prompt: str = "",
    ) -> str:
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        model = self._resolve_model_id(ImageProvider.FAL.value, target, style)
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"https://fal.run/{model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json=_fal_payload(model, prompt, w, h, is_adult, quality=quality, negative_prompt=negative_prompt),
            )
            resp.raise_for_status()
            data = resp.json()
            return data["images"][0]["url"]

    async def _call_huggingface(
        self, positive: str, negative: str, w: int, h: int, style: ImageStyle = ImageStyle.ANIME,
        target: ImageTarget = ImageTarget.SCENE,
    ) -> str:
        endpoint = (
            settings.huggingface_endpoint_background
            if target == ImageTarget.BACKGROUND and settings.huggingface_endpoint_background
            else settings.huggingface_endpoint_cover
            if target == ImageTarget.COVER and settings.huggingface_endpoint_cover
            else settings.huggingface_endpoint
        )
        if not endpoint:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                endpoint,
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
            # 버킷에 올리지 않는다. 부르는 쪽은 이 URL의 바이트를 받아 **다시** 제 자리에
            # 올리므로(`_load_from_url` → `_save_to_storage`, studio는 `studio_assets/`),
            # 여기서 올린 객체는 그 순간 고아가 된다 — 경로가 `image/{uuid}`라 나중에
            # 어느 생성물의 잔해인지 알 수도 없다. Vertex 쪽이 이미 이렇게 돌려준다.
            return f"data:image/webp;base64,{base64.b64encode(resp.content).decode()}"

    async def _call_vertex_imagen(self, positive: str, w: int, h: int, target: ImageTarget = ImageTarget.SCENE) -> str:
        """Vertex 이미지 생성. 배경 Gemini와 기존 Imagen 호출을 구분한다."""
        from app.shared.vertex_ai_service import _ensure_genai_init

        if target == ImageTarget.BACKGROUND:
            model_name = (
                settings.vertex_image_model_background
                or settings.vertex_imagen_model_background
                or settings.vertex_imagen_model
            )
        elif target == ImageTarget.COVER:
            model_name = settings.vertex_imagen_model_cover or settings.vertex_imagen_model
        else:
            model_name = settings.vertex_imagen_model

        # 1. Google GenAI 공유 클라이언트 (Vertex AI 모드)
        client = _ensure_genai_init("global" if model_name.startswith("gemini-") else None)
        if client is None:
            raise ImportError("google-genai client not available")

        if model_name.startswith("gemini-"):
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=positive,
                config=types.GenerateContentConfig(
                    response_modalities=[types.Modality.TEXT, types.Modality.IMAGE],
                    image_config=types.ImageConfig(aspect_ratio="9:16"),
                ),
            )
            for candidate in response.candidates or []:
                for part in (candidate.content.parts if candidate.content else []) or []:
                    blob = part.inline_data
                    if blob and blob.data:
                        mime_type = blob.mime_type or "image/png"
                        return f"data:{mime_type};base64,{base64.b64encode(blob.data).decode()}"
            raise AppError("GENERATION_FAILED")

        # 2. 이미지 생성 비동기 호출
        # Imagen은 Gemini 텍스트 생성과 달리 카테고리별 SafetySetting이 아니라
        # 단일 safety_filter_level(+person_generation)만 지원한다.
        # SDK가 자체적으로 비동기(.aio)를 지원하므로 run_in_executor가 필요 없습니다.
        response = await client.aio.models.generate_images(
            model=model_name,
            prompt=positive,
            config=types.GenerateImagesConfig(
                number_of_images=1,
                aspect_ratio="9:16",
                # block_none은 구글 allowlist 승인이 필요한 제한 기능이라 사용 불가.
                # 일반적으로 사용 가능한 가장 낮은 제한 등급인 block_only_high를 항상 사용한다.
                safety_filter_level="block_only_high",
                person_generation="allow_adult",
            ),
        )

        if not response or not response.generated_images:
            raise AppError("GENERATION_FAILED")

        # 3. 결과 데이터 추출
        # 차세대 SDK에서는 구조화된 퍼블릭 속성(.image.image_bytes)으로 제공됩니다.
        generated_image = response.generated_images[0]
        img_bytes = generated_image.image.image_bytes if generated_image.image else None
        if not img_bytes:
            from app.shared.vertex_ai_service import ContentSafetyError
            raise ContentSafetyError(
                f"Vertex Imagen 응답에 이미지 데이터가 없습니다. "
                f"(rai_filtered_reason={getattr(generated_image, 'rai_filtered_reason', None)})"
            )

        return f"data:image/png;base64,{base64.b64encode(img_bytes).decode()}"

    # ── Storage 저장 ──────────────────────────────────────
    async def _save_to_storage(
        self,
        webp_bytes: bytes,
        uid: str,
        content_id: str,
        target: ImageTarget,
    ) -> str:
        timestamp = int(datetime.now().timestamp())
        if target == ImageTarget.CHARACTER:
            path = f"image/char/{uid}/{content_id}/{timestamp}.webp"
        elif target == ImageTarget.COVER:
            path = f"image/cover/{uid}/{content_id}/{timestamp}.webp"
        elif target == ImageTarget.SCENE:
            path = f"image/scene/{uid}/{content_id}/{timestamp}.webp"
        else:
            path = f"image/{uid}/{content_id}/{timestamp}.webp"

        return await upload_bytes(webp_bytes, "image/webp", path)

    async def _load_from_url(self, raw_url: str) -> bytes:
        """URL(또는 data URI)에서 이미지 획득 → WebP 변환 → bytes 반환."""
        if raw_url.startswith("data:"):
            image_bytes = base64.b64decode(raw_url.split(",", 1)[1])
        else:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(raw_url)
                resp.raise_for_status()
                image_bytes = resp.content

        try:
            return self._convert_to_webp(image_bytes)
        except Exception as e:
            logger.warning(f"WebP conversion failed, using original bytes: {e}")
            return image_bytes

    def _convert_to_webp(self, image_bytes: bytes) -> bytes:
        try:
            from PIL import Image

            from app.shared.ai_watermark import XMP_PACKET
            img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
            buf = io.BytesIO()
            # 생성형 AI 표시를 파일 자체에 넣는다(IPTC digitalSourceType). 이미 여기서
            # 인코딩하므로 재인코딩이 더 붙지 않는다 — 인자 하나 값이다.
            img.save(buf, format="WEBP", quality=85, method=6, xmp=XMP_PACKET)
            return buf.getvalue()
        except ImportError:
            logger.warning("PIL not installed — skipping WebP conversion")
            return image_bytes

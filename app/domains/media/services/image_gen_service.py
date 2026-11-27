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
import re
import uuid
import logging
import httpx
import base64
from datetime import datetime, timezone, timedelta

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.config import get_settings
from app.shared.self_model import (SelfModelUnavailable, checkpoint_candidates, chosen_checkpoint, keeps_nationality,
                                   pick_checkpoint,
                                   sd_generate, self_model_requested)
from app.core.errors import AppError, AppPermissionError
from app.models.image import (
    ImageStyle, ImageTarget, ImageProvider,
    MAX_CHAR_REFS,
)
from app.models.transaction import TransactionType
from app.domains.media.services.prompt_gen_service import PromptGenService
from app.shared.ai_provenance import mark_images
from app.shared.media_storage import upload_bytes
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

# ── 자체 SDXL 프롬프트 ────────────────────────────────────
# SDXL은 긴 영어 문단을 75토큰 덩어리로 나눠 읽는다. 인물 묘사가 여러 덩어리에 걸치면
# 덩어리마다 사람을 하나씩 그려 두세 명이 나온다. 한 사람 그림은 'solo'를 맨 앞에 두고
# 여러 사람을 부정어로 막는다. 화풍(체크포인트)마다 권장 품질 태그도 붙인다.
SDXL_SOLO_TARGETS = {ImageTarget.CHARACTER, ImageTarget.CLOSEUP}
SDXL_SOLO_POS = "solo, single character, one person only, upper body portrait"
SDXL_SOLO_NEG = ("2girls, 2boys, multiple girls, multiple boys, multiple people, group, crowd, twins, clone, "
                 "duplicate, multiple views, split screen, collage, character sheet")
# SD 모델 프롬프트의 국적·혈통 표현. 혼혈·복합 국적·혈통 문구는 늘 지우고, 국적 한 단어는 장부에서
# 그 체크포인트가 받는다고 적힌 경우만 남긴다(self_model.keeps_nationality). 지시문을 어겨도 여기서 맞춘다.
# 옷·머리 모양 이름(french braid, chinese clothes, japanese clothes 등)은 남긴다.
_NAT = (r"(?:korean|japanese|chinese|taiwanese|thai|vietnamese|filipina|filipino|indian|russian|french|"
        r"german|italian|spanish|british|english|american|european|asian|east asian|caucasian|slavic|nordic|"
        r"scandinavian|latina|latino|african|arab)")
_NOT_PERSON = r"(?!\s+(?:braids?|clothes|dress|architecture|garden|food|tea|castle|house|room|style|lantern|umbrella|sword))"
# half-Korean half-Russian, Japanese-French → 첫 국적 하나
_COMPOUND = re.compile(rf"\b(?:half[- ])?({_NAT})(?:[- ](?:half[- ])?{_NAT})+\b{_NOT_PERSON}", re.I)
_HALF = re.compile(rf"\bhalf[- ]({_NAT})\b", re.I)
_NATIONALITY = re.compile(rf"\b(?:{_NAT}|mixed[- ]race|biracial)\b{_NOT_PERSON}", re.I)
_MIXED_WORDS = re.compile(r"\b(?:mixed[- ]race|biracial)\b", re.I)
_HERITAGE = re.compile(
    r"\b(?:of\s+)?mixed\s+(?:[\w-]+\s+){0,4}(?:heritage|descent|ethnicity|(?:facial\s+)?features)\b"
    r"|\b(?:of\s+)?[\w-]+\s+(?:heritage|descent)\b", re.I)


def strip_nationality(text: str, keep_single: bool = False) -> str:
    """SD 프롬프트의 국적·혈통 표현을 정리한다. keep_single이면 국적 한 단어는 남기고(복합 국적은 첫 국적으로),
    아니면 국적어를 모두 지운다. 지운 자리에 남는 빈 항목·겹친 쉼표·공백을 정리한다."""
    out = _HERITAGE.sub("", text)
    if keep_single:
        out = _MIXED_WORDS.sub("", _HALF.sub(r"\1", _COMPOUND.sub(r"\1", out)))
    else:
        out = _NATIONALITY.sub("", _COMPOUND.sub("", out))
    out = re.sub(r"\(\s*\)", "", out)
    out = re.sub(r"\s*,\s*(?:,\s*)+", ", ", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.])", r"\1", out)
    return re.sub(r"(^|\n)\s*,\s*", r"\1", out).strip()


# 자체 모델 화풍 칸 — 이 밖의 화풍은 애니 칸으로 그린다
_SELF_FAMILY = {ImageStyle.REALISTIC: "realistic", ImageStyle.SEMI_REALISTIC: "semi_realistic",
                ImageStyle.REAL_ANIME: "real_anime"}

# 성인 모델로 그릴 때 늘 붙이는 부정어(끌 수 없음)
SDXL_ADULT_MODEL_NEG = "child, loli, shota, underage, young-looking, teenager, school uniform"
SDXL_QUALITY_ANIME = ("masterpiece, high score, great score, absurdres",
                      "lowres, bad anatomy, bad hands, text, error, missing fingers, extra digits, cropped, "
                      "worst quality, low quality, low score, bad score, signature, watermark, username, blurry")
SDXL_QUALITY_REALISTIC = ("RAW photo, high quality, sharp focus, natural skin texture",
                          "cartoon, anime, illustration, painting, deformed, bad anatomy, lowres, worst quality, "
                          "watermark, text")
SDXL_QUALITY_REAL_ANIME = ("realistic, 2.5D, masterpiece, best quality, very aesthetic, absurdres",
                           "lowres, worst quality, low quality, bad anatomy, bad hands, extra fingers, "
                           "manga, comic, monochrome, text, watermark")
SDXL_QUALITY_SEMI = ("high quality, detailed, cinematic lighting",
                     "lowres, worst quality, deformed, bad anatomy, watermark, text")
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
        from app.shared.moderation_service import check_text, nsfw_unfiltered
        # 성인 작품이거나, 사용자가 NSFW 필터를 해제했으면 안전 호출을 하지 않는다
        if is_adult or nsfw_unfiltered(self.db, uid):
            return
        mod = await check_text(self.db, uid, "content_context", prompt, is_adult=False, content_id=content_id)
        if not mod.allowed:
            raise AppError("CONTENT_MODERATION_BLOCKED", categories=mod.categories)
        if mod.error:
            raise AppError("MODERATION_UNAVAILABLE")

    # ── 캐릭터 이미지 (creator dashboard, 1보석) ─────────
    # ── 캐릭터 클로즈업(버스트샷) 이미지 생성 (전신 이미지 img2img 참조, 스타일 입력 없이 원본 유지, 1보석) ──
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
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        pub_data = pub_doc.to_dict() if pub_doc.exists else {}
        if pub_data.get("author_uid") != uid:          # 남의 작품 표지를 바꾸지 못한다
            raise AppPermissionError("NOT_CONTENT_OWNER")
        chars_static, ref_urls = await self._canon_cover_characters(content_id, character_ids[:MAX_CHAR_REFS])

        gem_cost = min(len(ref_urls) + 1, COVER_IMAGE_GEM_COST_MAX)

        self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)

        is_adult = pub_data.get("is_adult", False)
        title = pub_data.get("title", "")
        synopsis = priv_data.get("synopsis", "") or pub_data.get("synopsis", "")

        positive, negative = await self.prompt_gen.cover_prompt(
            title, synopsis, chars_static, style,
            is_adult=is_adult,
            era=self._get_era(content_id),
            sdxl=self._self_image_on(),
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
    # ── 멀티 배경 이미지 생성 (백엔드 자체 동작, 0 보석) ──────
    # ── 장면 프롬프트 빌드 ────────────────────────────────
    # ── 미디어 메타데이터 Firestore 저장 ─────────────────
    async def generate_play_scene(self, uid: str, session_id: str, style: ImageStyle) -> dict:
        """원작 도서관 플레이 세션의 지금 장면 그림 (2보석). 장면 인물의 초상화를 참조로 쓴다."""
        from app.domains.media.services.play_scene_media import play_scene_inputs, set_scene_background

        src = await play_scene_inputs(self.db, uid, session_id)
        content_id, is_adult = src["content_id"], src["is_adult"]
        self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)
        positive, negative = await self.prompt_gen.scene_prompt(
            src["scene"], src["chars_info"], style,
            is_adult=is_adult,
            era=self._get_era(content_id),
            nationality=_UI_LANGUAGE_NATIONALITY.get(src["session"].get("language") or "ko", "Korean"),
            sdxl=self._self_image_on(),
        )
        await self._assert_prompt_moderation(uid, content_id, positive, is_adult)
        tx = self.credit.apply_gem(uid=uid, amount=-SCENE_IMAGE_GEM_COST, rate=0,
                                   tx_type=TransactionType.SCENE_IMAGE_GEN, content_id=content_id)
        try:
            raw_url = await self._call_provider(positive, negative, ImageTarget.SCENE, style,
                                                ref_urls=src["ref_urls"] or None, is_adult=is_adult)
            url = await self._save_to_storage(await self._load_from_url(raw_url), uid, content_id, ImageTarget.SCENE)
            media_id = await self._save_media_metadata(
                uid=uid, media_type="image", url=url, scene_id=src["scene_id"], content_id=content_id)
            set_scene_background(self.db, session_id, url)
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {"image_url": url, "gem_spent": SCENE_IMAGE_GEM_COST, "gem_balance": tx["balance_after"],
                    "style": style, "media_id": media_id}
        except Exception as e:
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            handle_generation_failure(
                self.db, self.credit, uid, content_id, e,
                refund_amount=SCENE_IMAGE_GEM_COST, refund_tx_type=TransactionType.SCENE_IMAGE_GEN_REFUND,
                fail_label="Play scene image generation",
            )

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

        else:
            raise AppError("UNKNOWN_TARGET", target=target)

        return {"content_id": content_id, "target": target, "url": ""}

    # ── 프롬프트 빌드 (캐릭터/배경) ───────────────────────────
    async def _canon_cover_characters(self, content_id: str, character_ids: list[str]) -> tuple[list[dict], list[str]]:
        """표지에 넣을 원작 인물: 카드(이름·소개) + 장면에서 만들어 둔 초상화·목소리(성별·나이대)."""
        if not character_ids:
            return [], []
        from app.domains.canon.store import get_canon_store
        store = get_canon_store()
        cards = {c["character_id"]: c for c in (await store.get("canon_characters", content_id) if store else [])}
        media_coll = self.db.collection("contents_private").document(content_id).collection("canon_media")
        statics, refs = [], []
        for cid in character_ids:
            card = cards.get(cid)
            if not card:
                continue
            media = (media_coll.document(cid).get().to_dict() or {})
            voice = media.get("voice") or {}
            statics.append({"name": card["name"], "gender": voice.get("gender", ""),
                            "age_group": voice.get("age_group", ""), "appearance": card.get("description", "")})
            if media.get("status") == "ready" and media.get("image_url"):
                refs.append(media["image_url"])
        return statics, refs[:MAX_CHAR_REFS]

    def _get_is_adult(self, content_id: str) -> bool:
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        return bool((pub_doc.to_dict() or {}).get("is_adult", False)) if pub_doc.exists else False

    def _get_era(self, content_id: str) -> str:
        try:
            doc = self.db.collection("contents_private").document(content_id).get()
            # 원작 도서관의 세계 노트(영어 한 줄) — 옛 background.era는 새 작품에 없다
            world = ((doc.to_dict() or {}).get("canon") or {}).get("world") or {} if doc.exists else {}
            return world.get("era_en") or world.get("era") or ""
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
            ImageStyle.REAL_ANIME:     settings.image_model_semi_realistic,   # 평소 공급자에는 세미리얼 모델로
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

    @staticmethod
    def _self_image_on() -> bool:
        """이번 요청을 자체 이미지 모델(참조 이미지 없는 SDXL)이 그리는가 — 프롬프트를 그에 맞게 만든다."""
        return self_model_requested() and bool(settings.self_image_url)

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

        if self._self_image_on():
            try:
                return await self._call_self_image(positive, negative, w, h, style, target=target)
            except SelfModelUnavailable as e:
                logger.warning(f"Self image model unavailable, falling back: {e}")

        if ref_urls:
            if provider == "sdwebui":
                return await self._call_sd_webui_img2img(positive, negative, w, h, ref_urls, style)
            elif provider == "replicate":
                return await self._call_replicate_img2img(positive, negative, w, h, ref_urls, style, target=target)
            elif provider == "fal":
                return await self._call_fal_img2img(positive, w, h, ref_urls, target=target, is_adult=is_adult)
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

    def _self_image_profile(self, style: ImageStyle,
                            target: ImageTarget | None = None) -> tuple[str | None, dict, tuple[str, str]]:
        """화풍별 (체크포인트, 샘플링, 품질 태그). 어드민이 이 화풍에 고른 체크포인트가 있으면 그것으로,
        없으면 칸 설정으로. 화풍 체크포인트가 없으면 기본(애니) 것으로."""
        family = _SELF_FAMILY.get(style, "anime")
        chosen = chosen_checkpoint(family)
        if chosen:
            logger.info(f"self image {family}: {chosen['file']} (chosen{', adult' if chosen['adult'] else ''})")
        if family == "realistic" and (chosen or settings.self_image_checkpoint_realistic):
            if chosen:
                choice = chosen["file"]
            else:
                # 실사는 후보군: 장부(SELF_IMAGE_LEDGER)에 이 그림 종류를 잘한다고 적힌 후보로 그리고, 고른 것을 남긴다
                choice, why = pick_checkpoint(checkpoint_candidates(settings.self_image_checkpoint_realistic),
                                              target.value if target else None)
                logger.info(f"self image realistic: {choice} for {target.value if target else '-'} ({why})")
            checkpoint, sampling, quality = choice, {
                "steps": 30, "cfg_scale": 4.5, "sampler_name": "DPM++ 2M", "scheduler": "Karras"}, SDXL_QUALITY_REALISTIC
        elif family == "real_anime" and (chosen or settings.self_image_checkpoint_real_anime):
            if chosen:
                choice = chosen["file"]
            else:
                # 리얼애니도 후보군: 장부로 고르고 남긴다
                choice, why = pick_checkpoint(checkpoint_candidates(settings.self_image_checkpoint_real_anime),
                                              target.value if target else None)
                logger.info(f"self image real_anime: {choice} for {target.value if target else '-'} ({why})")
            checkpoint, sampling, quality = choice, {
                "steps": 28, "cfg_scale": 6.0, "sampler_name": "DPM++ 2M", "scheduler": "Karras"}, SDXL_QUALITY_REAL_ANIME
        elif family == "semi_realistic" and (chosen or settings.self_image_checkpoint_semi_realistic):
            checkpoint, sampling, quality = (chosen["file"] if chosen else settings.self_image_checkpoint_semi_realistic), {
                "steps": 30, "cfg_scale": 5.0, "sampler_name": "DPM++ 2M", "scheduler": "Karras"}, SDXL_QUALITY_SEMI
        else:
            anime = chosen_checkpoint("anime")
            return (anime["file"] if anime else settings.self_image_checkpoint), {
                "steps": 25, "cfg_scale": 5.0, "sampler_name": "Euler a", "scheduler": "Automatic"}, SDXL_QUALITY_ANIME
        # 터보 모델은 어느 화풍 칸에 있든 적은 단계·낮은 CFG(모델 카드 권장값)
        if "turbo" in checkpoint.lower():
            sampling = {"steps": 8, "cfg_scale": 2.0, "sampler_name": "DPM++ SDE", "scheduler": "Karras"}
        return checkpoint, sampling, quality

    @staticmethod
    def _sdxl_prompts(positive: str, negative: str, target: ImageTarget | None,
                      quality: tuple[str, str]) -> tuple[str, str]:
        solo = target in SDXL_SOLO_TARGETS
        pos = ", ".join(p for p in ((SDXL_SOLO_POS if solo else ""), positive.strip(), quality[0]) if p)
        neg = ", ".join(n for n in (negative.strip(), (SDXL_SOLO_NEG if solo else ""), quality[1]) if n)
        return pos, neg

    @staticmethod
    def _is_adult_checkpoint(style: ImageStyle, checkpoint: str | None) -> bool:
        family = _SELF_FAMILY.get(style, "anime")
        for fam in (family, "anime"):
            c = chosen_checkpoint(fam)
            if c and c["file"] == checkpoint:
                return c["adult"]
        return False

    async def _call_self_image(self, positive: str, negative: str, w: int, h: int,
                               style: ImageStyle = ImageStyle.ANIME, target: ImageTarget | None = None) -> str:
        """자체 이미지(PC의 SD WebUI, SDXL). 화풍별 체크포인트로 그리고, 참조 이미지(ref_urls)는 쓰지 않는다."""
        checkpoint, sampling, quality = self._self_image_profile(style, target)
        # 자체 모델은 1인만 그린다: 배경이 아니면 어떤 그림이든 1인 태그를 붙인다
        solo_target = target if target == ImageTarget.BACKGROUND else ImageTarget.CHARACTER
        positive = strip_nationality(positive, keep_single=keeps_nationality(checkpoint))
        positive, negative = self._sdxl_prompts(positive, negative, solo_target, quality)
        if self._is_adult_checkpoint(style, checkpoint):
            # 성인 모델은 성인 인물만: 어려 보이는 외형은 어떤 설정에서도 막는다
            negative = f"{negative}, {SDXL_ADULT_MODEL_NEG}" if negative else SDXL_ADULT_MODEL_NEG
        payload: dict = {"prompt": positive, "negative_prompt": negative,
                         "width": int(w), "height": int(h), **sampling}
        if checkpoint:
            payload["override_settings"] = {"sd_model_checkpoint": checkpoint}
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
            ImageStyle.REAL_ANIME:     settings.sdwebui_model_semi_realistic,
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
        self, positive: str, w: int, h: int, ref_urls: list[str], target: ImageTarget = ImageTarget.SCENE,
        is_adult: bool = False,
    ) -> str:
        """fal 참조 이미지 생성. 안전 검사는 텍스트→이미지(_fal_payload)와 같이 NSFW 플래그(is_adult)를 따른다:
        NSFW 허용이면 끄고(여러 장 참조는 safety_tolerance 6), 아니면 켠다(fal 기본 2)."""
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        if len(ref_urls) > 1:
            model = settings.fal_img2img_model_multi or settings.fal_img2img_model
            payload = {"prompt": positive, "image_urls": ref_urls, "safety_tolerance": 6 if is_adult else 2}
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
                "enable_safety_checker": not is_adult,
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

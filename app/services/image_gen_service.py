"""
이미지 생성 서비스
- 단계별 이미지 제공자 전환: Local Server(개발) → Replicate 또는 Fal.ai(초기운영) → HuggingFace(운영)
- 1보석 선차감 → 생성 → 실패 시 100% 환불
- 생성된 이미지 WebP 변환 후 Cloud Storage + CDN 저장
- 캐릭터 이미지: 배경 투명, contents_private에 캐싱
- 배경 이미지: 시스템 공통 캐싱
"""
import io
import uuid
import logging
import httpx
import base64
from pathlib import Path
from typing import Optional

from google.cloud.firestore import Client
from google.cloud import storage as gcs

from app.core.config import get_settings
from app.models.image import (
    ImageStyle, ImageTarget,
    STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP,
)
from app.models.transaction import TransactionType
from app.services.prompt_builder import PromptBuilder
from app.services.credit_engine import CreditEngine
from app.services.monitor_service import MonitorService
from app.models.monitor import RequestType

import replicate # Replicate 클라이언트는 이미지 생성 API 호출 시점에만 임포트 (초기 로딩 시간 최적화)

logger = logging.getLogger(__name__)

settings = get_settings()

IMAGE_GEM_COST = 1
ANIMAGINE_WIDTH = 832
ANIMAGINE_HEIGHT = 1216   # 캐릭터 세로형
BG_WIDTH = 1216
BG_HEIGHT = 832            # 배경 가로형


class ImageGenService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)
        self.prompt_builder = PromptBuilder()
        self.monitor = MonitorService(db)

    # ── 메인 엔트리 ───────────────────────────────────────
    async def generate(
        self,
        uid: str,
        content_id: str,
        target: ImageTarget,
        style: ImageStyle,
        character_id: Optional[str] = None,
        prompt_override: Optional[str] = None,
    ) -> dict:
        """
        이미지 생성 메인 흐름
        1. 캐시 확인 (동일 캐릭터+화풍 이미 생성된 경우 재사용)
        2. 보석 선차감
        3. 프롬프트 생성
        4. 이미지 생성 API 호출
        5. WebP 변환 + Cloud Storage 저장
        6. CDN URL 반환
        7. 실패 시 100% 보석 환불
        """
        # 캐시 확인
        cache_url = await self._check_cache(content_id, target, character_id, style)
        if cache_url:
            gem_balance = self._get_gem_balance(uid)
            return {
                "image_url": cache_url,
                "gem_spent": 0,
                "gem_balance": gem_balance,
                "style": style,
                "is_cached": True,
            }

        # 모니터링: 예산 캡 + 유저 일일 한도 검사
        try:
            self.monitor.check_and_increment(uid, RequestType.IMAGE_GEN)
        except ValueError as e:
            raise ValueError(str(e))

        # 보석 선차감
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
            # 프롬프트 빌드
            positive, negative = await self._build_prompt(
                content_id, target, character_id, style, prompt_override
            )

            # 이미지 생성
            raw_url = await self._call_provider(positive, negative, target)

            # WebP 변환 + 스토리지 저장
            cdn_url = await self._save_to_storage(raw_url, content_id, target, character_id, style)

            # 캐시 저장
            await self._save_cache(content_id, target, character_id, style, cdn_url)

            logger.info(f"Image generated: {cdn_url}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=True, content_id=content_id)
            return {
                "image_url": cdn_url,
                "gem_spent": IMAGE_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
                "is_cached": False,
            }

        except Exception as e:
            # 생성 실패 → 100% 보석 환불
            logger.error(f"Image generation failed: {e}")
            self.monitor.log_request(uid, RequestType.IMAGE_GEN, success=False, content_id=content_id)
            try:
                self.credit.apply_gem(
                    uid=uid,
                    amount=IMAGE_GEM_COST,
                    rate=0,
                    tx_type=TransactionType.IMAGE_GEN_REFUND,
                    content_id=content_id,
                )
                logger.info(f"Gem refunded for failed generation: {uid}")
            except Exception as re:
                logger.error(f"Gem refund failed: {re}")
            raise ValueError("Image generation failed. Gem has been refunded.")

    # ── 프롬프트 빌드 ─────────────────────────────────────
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
                (c for c in priv_data.get("characters", []) if c["character_id"] == character_id),
                None,
            )
            if not char:
                raise ValueError("Character not found")
            return self.prompt_builder.build_character_prompt(
                char.get("internal", {}), char.get("external", {}), style
            )
        else:
            bg = priv_data.get("background", {})
            return self.prompt_builder.build_background_prompt(bg, style)

    # ── 제공자 호출 (환경별 자동 전환) ─────────────────────
    async def _call_provider(
        self, positive: str, negative: str, target: ImageTarget
    ) -> str:
        """설정된 IMAGE_PROVIDER에 따라 자동 라우팅"""
        provider = settings.image_provider
        w = ANIMAGINE_WIDTH if target == ImageTarget.CHARACTER else BG_WIDTH
        h = ANIMAGINE_HEIGHT if target == ImageTarget.CHARACTER else BG_HEIGHT

        if provider == "sdwebui":
            return await self._call_sd_webui(positive, negative, w, h)
        elif provider == "replicate":
            return await self._call_replicate(positive, negative, w, h)
        elif provider == "fal":
            return await self._call_fal(positive, negative, w, h)
        elif provider == "huggingface":
            return await self._call_huggingface(positive, negative, w, h)
        else:
            raise ValueError(f"Unknown image provider: {provider}")

    async def _call_sd_webui(self, positive: str, negative: str, w: int, h: int) -> str:
        """SD WebUI — 로컬 API 호출 및 URL 반환 (Replicate 인터페이스와 통일)"""
        
        # 1. 저장 경로 설정 (프로젝트 루트의 'static/generated' 폴더)
        upload_dir = Path("static/generated")
        upload_dir.mkdir(parents=True, exist_ok=True)

        async with httpx.AsyncClient(timeout=60) as client:
            # 2. SD WebUI 표준 API 페이로드
            payload = {
                "prompt": positive,
                "negative_prompt": negative,
                "width": int(w),
                "height": int(h),
                "steps": 20,
                "cfg_scale": 7.0,
                "sampler_name": "DPM++ 2M Karras",  # Replicate와 동일한 스케줄러 설정
            }

            # 3. API 호출 (endpoint 주의: /sdapi/v1/txt2img)
            resp = await client.post(
                f"{settings.local_api_url}/sdapi/v1/txt2img",
                json=payload
            )
            
            # 400 Bad Request 등 에러 발생 시 상세 로깅
            if resp.status_code != 200:
                print(f"SD WebUI Error: {resp.text}")
            resp.raise_for_status()

            data = resp.json()

            # 4. Base64 이미지 추출 및 파일 저장
            # SD WebUI는 'images' 키에 base64 문자열 리스트를 반환합니다.
            image_base64 = data["images"][0]
            
            file_name = f"{uuid.uuid4()}.png"
            file_path = upload_dir / file_name
            
            with open(file_path, "wb") as f:
                f.write(base64.b64decode(image_base64))

            # 5. Replicate와 동일하게 최종 접근 가능한 URL 문자열 반환
            # settings.base_url은 'http://localhost:8000' 형태여야 함
            return f"{settings.base_url}/static/generated/{file_name}"
    
    async def _call_replicate(
        self,
        positive: str,
        negative: str,
        w: int,
        h: int,
    ) -> str:
        """Replicate — Animagine XL 3.1"""

        if not settings.replicate_api_token:
            raise ValueError("REPLICATE_API_TOKEN not configured")

        try:
            client = replicate.Client(
                api_token=settings.replicate_api_token
            )

            output = client.run(
                settings.replicate_model_id,
                input={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "width": int(w),
                    "height": int(h),
                    "num_inference_steps": 28,
                    "guidance_scale": 7.0,
                    "quality_selector": "Standard v3.1"
                },
            )

            # Replicate 응답: URL 리스트
            if isinstance(output, list):
                if not output:
                    raise ValueError("Replicate returned empty output")

                return str(output[0])

            # 단일 URL 응답
            result = str(output)

            if not result.startswith("http"):
                raise ValueError(f"Invalid Replicate output: {result}")

            return result

        except Exception as e:
            logger.exception("Replicate generation failed")
            raise ValueError(f"Replicate error: {str(e)}")

    async def _call_fal(self, positive: str, negative: str, w: int, h: int) -> str:
        """Fal.ai — 초기 운영 단계 검토"""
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
        """HuggingFace — 본격 운영 단계 (자체 호스팅)"""
        hf_endpoint = getattr(settings, "huggingface_endpoint", None)
        if not hf_endpoint:
            raise ValueError("HUGGINGFACE_ENDPOINT not configured")

        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                hf_endpoint,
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
            # HuggingFace inference endpoint는 이미지 바이너리 반환
            return await self._upload_bytes_to_storage(resp.content, "webp")

    # ── Storage 저장 ──────────────────────────────────────
    async def _save_to_storage(
        self,
        raw_url: str,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
    ) -> str:
        """이미지 다운로드 → WebP 변환 → Cloud Storage 업로드 → CDN URL 반환"""
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(raw_url)
                resp.raise_for_status()
                image_bytes = resp.content

            # WebP 변환
            webp_bytes = self._convert_to_webp(image_bytes)

            # 저장 경로 결정
            if target == ImageTarget.CHARACTER:
                path = f"generated/chars/{content_id}/{character_id}_{style}.webp"
            else:
                path = f"generated/bg/{content_id}_{style}.webp"

            return await self._upload_bytes_to_storage(webp_bytes, "webp", path)

        except Exception as e:
            logger.warning(f"Storage save failed, returning raw URL: {e}")
            return raw_url  # fallback: 원본 URL 반환

    def _convert_to_webp(self, image_bytes: bytes) -> bytes:
        """PIL로 WebP 변환 (없으면 원본 반환)"""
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
        self, data: bytes, fmt: str, path: Optional[str] = None
    ) -> str:
        """Cloud Storage 업로드 → CDN URL 반환"""
        if path is None:
            path = f"generated/{uuid.uuid4().hex}.{fmt}"

        try:
            bucket = gcs.Client().bucket(settings.gcs_bucket_name)
            blob = bucket.blob(path)
            blob.upload_from_string(data, content_type=f"image/{fmt}")
            blob.make_public()

            # Firebase Hosting CDN URL
            cdn_base = f"https://storage.googleapis.com/{settings.gcs_bucket_name}"
            return f"{cdn_base}/{path}"

        except Exception as e:
            logger.error(f"GCS upload failed: {e}")
            raise

    # ── 캐시 관리 ─────────────────────────────────────────
    async def _check_cache(
        self,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
    ) -> Optional[str]:
        """Firestore 이미지 캐시 확인"""
        try:
            cache_id = self._cache_id(content_id, target, character_id, style)
            doc = self.db.collection("image_cache").document(cache_id).get()
            if doc.exists:
                return doc.to_dict().get("url")
        except Exception:
            pass
        return None

    async def _save_cache(
        self,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
        url: str,
    ) -> None:
        """Firestore 이미지 캐시 저장"""
        try:
            cache_id = self._cache_id(content_id, target, character_id, style)
            self.db.collection("image_cache").document(cache_id).set({
                "url": url,
                "content_id": content_id,
                "target": target.value,
                "character_id": character_id,
                "style": style.value,
            })
        except Exception as e:
            logger.warning(f"Cache save failed: {e}")

    def _cache_id(
        self,
        content_id: str,
        target: ImageTarget,
        character_id: Optional[str],
        style: ImageStyle,
    ) -> str:
        char_part = character_id or "bg"
        return f"{content_id}_{char_part}_{style.value}"

    def _get_gem_balance(self, uid: str) -> int:
        try:
            data = self.db.collection("users").document(uid).get().to_dict() or {}
            return data.get("credits", {}).get("gem", 0)
        except Exception:
            return 0

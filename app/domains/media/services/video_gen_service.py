"""
비디오 생성 서비스
- 장면 동영상: 10보석 (gameplay)
- 흐름: AI 프롬프트 생성 → 장면 키프레임 이미지 생성 → 이미지로 비디오 생성 (img2vid)
- 프로바이더: replicate, fal, seedance, veo, kling, runway, pika
- 화풍별 모델 환경변수 라우팅
- 실패 시 10보석 환불
"""
import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import uuid
from typing import Optional
from urllib.parse import quote, unquote

import httpx
import numpy as np
import replicate
import soundfile as sf
from datetime import datetime, timezone, timedelta
from google.cloud.firestore import Client

from app.core.config import get_settings
from app.core.errors import AppError
from app.utils.scene import fetch_session_scene, fetch_multi_instance_scene
from app.models.image import ImageStyle, STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP, MAX_CHAR_REFS
from app.models.transaction import TransactionType
from app.shared.credit_engine import CreditEngine
from app.domains.media.services.prompt_gen_service import PromptGenService
from app.shared.monitor_service import MonitorService
from app.shared.media_storage import upload_bytes
from app.models.monitor import RequestType

from google.cloud import storage


logger = logging.getLogger(__name__)
settings = get_settings()

SCENE_VIDEO_GEM_COST = 10
VIDEO_WIDTH = 832
VIDEO_HEIGHT = 1216


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _kling_jwt(api_key: str, secret_key: str) -> str:
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode()
    ).rstrip(b"=").decode()
    now = int(time.time())
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {"iss": api_key, "exp": now + 1800, "nbf": now - 5},
            separators=(",", ":"),
        ).encode()
    ).rstrip(b"=").decode()
    msg = f"{header}.{payload}"
    sig = base64.urlsafe_b64encode(
        hmac.new(secret_key.encode(), msg.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    return f"{msg}.{sig}"


class VideoGenService:
    def __init__(self, db: Client):
        self.db = db
        self.credit = CreditEngine(db)
        self.prompt_gen = PromptGenService()
        self.monitor = MonitorService(db)

    # ── 공개 진입점 ──────────────────────────────────────────

    async def generate(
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
        if not scene_data:
            raise AppError("SCENE_DATA_EMPTY")
        
        timestamp = int(datetime.now().timestamp())

        context_path = f"media/context/{uid}/{content_id}/{timestamp}.json"
        context_bytes = json.dumps(scene_data, ensure_ascii=False, default=str).encode()
        await self._upload_to_storage(context_bytes, "application/json", context_path)

        self.monitor.check_and_increment(uid, RequestType.SCENE_VIDEO_GEN)

        # 1. AI 이미지+비디오 프롬프트 생성 (과금 전 — NSFW 비허용 시 모더레이션
        # 확인 후에만 보석 차감·AI 호출로 진행한다)
        from app.domains.media.services.image_gen_service import ImageGenService
        img_svc = ImageGenService(self.db)
        char_states = layer2_state.get("char_states", {})
        all_chars_info = img_svc._get_scene_chars_info(content_id, scene_data, char_states)
        # background 위치(배경 인물)는 키프레임 프롬프트에서 제외하고, 나머지 중 최대 4명만 사용
        chars_info = [c for c in all_chars_info if c.get("position") != "background"][:MAX_CHAR_REFS]
        from app.domains.media.services.model3d_references import character_references
        from app.models.image import ImageTarget
        ref_urls, reference_model_ids = await character_references(
            self.db, content_id, chars_info, reference_mode)
        if reference_model_ids and img_svc._resolve_provider(ImageTarget.SCENE) not in ("fal", "replicate", "sdwebui"):
            raise AppError("MODEL3D_REFERENCE_PROVIDER_UNSUPPORTED")
        is_adult = self._get_is_adult(content_id)
        image_prompt, video_prompt = await self.prompt_gen.scene_video_prompt(
            scene_data, chars_info, style,
            is_adult=is_adult,
            era=img_svc._get_era(content_id),
            world_state=layer2_state.get("world_state", {}),
        )
        await img_svc._assert_prompt_moderation(uid, content_id, f"{image_prompt}\n{video_prompt}", is_adult)

        tx = self.credit.apply_gem(
            uid=uid,
            amount=-SCENE_VIDEO_GEM_COST,
            rate=0,
            tx_type=TransactionType.SCENE_VIDEO_GEN,
            content_id=content_id,
        )
        gem_balance = tx["balance_after"]

        storage_path = f"media/videos/{uid}/{content_id}/{timestamp}.mp4"

        try:
            # 2. 키프레임 이미지 생성 (장면 배경 및 썸네일)
            # position에 front가 포함되면 클로즈업(버스트샷), 그 외(rear 등)는 전신샷을 참조로 사용
            keyframe_url, keyframe_gs_url = await self._generate_keyframe(uid, content_id, image_prompt, style, ref_urls)

            # 3. 키프레임을 장면 배경으로 저장
            try:
                self.db.collection("gameSessions").document(session_id).update({
                    "current_scene.background_image_url": keyframe_url,
                })
            except Exception as _e:
                logger.warning(f"Failed to update background_image_url: {_e}")

            # 4. 키프레임 → 비디오 생성 (img2vid)
            video_url = await self._call_provider_img2vid(
                video_prompt, keyframe_url,
                keyframe_gs_url=keyframe_gs_url, uid=uid, content_id=content_id,
            )
            # Veo 등 GCS 직접 저장 프로바이더는 gs:// URI를 반환한다 — 이후 단계
            # (TTS 합성 다운로드, 클라이언트 재생)는 HTTPS URL을 전제하므로 변환한다.
            if video_url.startswith("gs://"):
                video_url = await self._gs_to_https_url(video_url)

            # 5. 장면 대사 TTS 합성 → 비디오에 오디오 트랙으로 입히기
            # (실패 시 오디오 없는 원본 영상으로 진행)
            https_url = video_url
            try:
                https_url = await self._merge_tts_audio(
                    video_url, scene_data, content_id, storage_path,
                )
            except Exception as _ae:
                logger.warning(f"Failed to merge TTS audio into video: {_ae}")

            media_id = await self._save_media_metadata(
                uid=uid, url=https_url, scene_id=scene_id,
                content_id=content_id, thumbnail_url=keyframe_url,
                reference_model_ids=reference_model_ids,
            )
            logger.info(f"Scene video generated: {https_url}")
            self.monitor.log_request(uid, RequestType.SCENE_VIDEO_GEN, success=True, content_id=content_id)
            return {
                "video_url": https_url,
                "thumbnail_url": keyframe_url,
                "gem_spent": SCENE_VIDEO_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
                "media_id": media_id,
                "reference_model_ids": reference_model_ids,
            }

        except Exception as e:
            self.monitor.log_request(uid, RequestType.SCENE_VIDEO_GEN, success=False, content_id=content_id)
            from app.domains.media.services.image_gen_service import handle_generation_failure
            handle_generation_failure(
                self.db, self.credit, uid, content_id, e,
                refund_amount=SCENE_VIDEO_GEM_COST, refund_tx_type=TransactionType.SCENE_VIDEO_GEN_REFUND,
                fail_label="Scene video generation",
            )

    # ── 키프레임 이미지 생성 ──────────────────────────────────

    async def _generate_keyframe(
        self,
        uid: str,
        content_id: str,
        prompt: str,
        style: ImageStyle,
        ref_urls: list[str],
    ) -> tuple[str, str]:
        """키프레임 이미지 생성 → (https_url, gs_url) 반환."""
        from app.models.image import ImageTarget
        from app.domains.media.services.image_gen_service import ImageGenService

        img_svc = ImageGenService(self.db)
        raw_url = await img_svc._call_provider(
            prompt, "", ImageTarget.SCENE, style, ref_urls=ref_urls or None, is_adult=self._get_is_adult(content_id)
        )
        https_url = raw_url

        if raw_url.startswith("file://"):
            local_path = raw_url[7:]
            with open(local_path, "rb") as f:
                image_bytes = f.read()
            timestamp = int(datetime.now().timestamp())
            https_url = await upload_bytes(image_bytes, "image/png", f"media/keyframe/{uid}/{content_id}/{timestamp}.png")

        if not https_url.startswith("https://firebasestorage.googleapis.com"):
            # 외부 프로바이더(replicate/fal 등) URL은 gcs_uri로 변환할 수 없으므로
            # 이미지를 다운로드해 Firebase Storage에 재업로드한다 (Veo img2vid 등에서 사용).
            if raw_url.startswith("file://"):
                local_path = raw_url[7:]
                with open(local_path, "rb") as f:
                    image_bytes = f.read()
            elif raw_url.startswith("data:"):
                # Vertex Imagen 등 base64 data URI 반환 프로바이더 — HTTP로 가져올 수
                # 없으므로(URL로 취급 시 매우 긴 문자열이 되어 "URL too long" 오류 발생)
                # base64 페이로드를 직접 디코드한다.
                image_bytes = base64.b64decode(raw_url.split(",", 1)[1])
            else:
                async with httpx.AsyncClient(timeout=60) as client:
                    resp = await client.get(https_url)
                    resp.raise_for_status()
                    image_bytes = resp.content

            timestamp = int(datetime.now().timestamp())
            https_url = await upload_bytes(image_bytes, "image/png", f"media/keyframe/{uid}/{content_id}/{timestamp}.png")
            
            
        gs_url = self._firebase_url_to_gs(https_url)

        return https_url, gs_url

    @staticmethod
    async def _gs_to_https_url(gs_url: str) -> str:
        """gs://bucket/path URI를 Firebase Storage HTTPS URL로 변환.
        기존 블롭에 다운로드 토큰 메타데이터를 부여해 재업로드 없이 처리한다."""
        bucket_name, blob_path = gs_url[len("gs://"):].split("/", 1)

        def _patch_token() -> str:
            blob = storage.Client().bucket(bucket_name).blob(blob_path)
            token = str(uuid.uuid4())
            blob.metadata = {"firebaseStorageDownloadTokens": token}
            blob.patch()
            return token

        token = await asyncio.to_thread(_patch_token)
        return (
            f"https://firebasestorage.googleapis.com/v0/b/{bucket_name}/o/"
            f"{quote(blob_path, safe='')}?alt=media&token={token}"
        )

    @staticmethod
    def _firebase_url_to_gs(firebase_url: str) -> str:
        """Firebase Storage HTTPS URL → gs:// URI 변환."""
        # https://firebasestorage.googleapis.com/v0/b/{bucket}/o/{encoded_path}?...
        try:
            path_part = firebase_url.split("/o/")[1].split("?")[0]
            decoded = unquote(path_part)
            bucket = firebase_url.split("/b/")[1].split("/o/")[0]
            return f"gs://{bucket}/{decoded}"
        except (IndexError, ValueError):
            return ""

    # ── img2vid 프로바이더 라우팅 ─────────────────────────────

    async def _call_provider_img2vid(
        self, prompt: str, image_url: str,
        keyframe_gs_url: str = "", uid: str = "", content_id: str = "",
    ) -> str:
        provider = settings.video_provider
        if not provider:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        if provider == "replicate":
            return await self._call_replicate_img2vid(prompt, image_url)
        if provider == "fal":
            return await self._call_fal_img2vid(prompt, image_url)
        if provider == "veo":
            return await self._call_veo(prompt, keyframe_gs_url, uid, content_id)
        if provider == "seedance":
            return await self._call_seedance_img2vid(prompt, image_url)
        if provider == "kling":
            return await self._call_kling_img2vid(prompt, image_url, uid, content_id)
        if provider == "runway":
            return await self._call_runway_img2vid(prompt, image_url, uid, content_id)
        if provider == "pika":
            return await self._call_pika_img2vid(prompt, image_url)
        raise ValueError(f"Unknown VIDEO_PROVIDER: {provider}")

    # ── Replicate img2vid ──────────────────────────────────────

    async def _call_replicate_img2vid(self, prompt: str, image_url: str) -> str:
        if not settings.replicate_api_token:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        try:
            client = replicate.Client(api_token=settings.replicate_api_token)
            output = client.run(
                settings.video_img2vid_model,
                input={
                    "input_image": image_url,
                    "motion_bucket_id": 127,
                    "fps": 6,
                    "noise_aug_strength": 0.02,
                },
            )
            result = str(output[0]) if isinstance(output, list) else str(output)
            if not result.startswith("http"):
                raise ValueError(f"Invalid Replicate output: {result}")
            return result
        except Exception as e:
            raise ValueError(f"Replicate img2vid error: {e}")

    # ── fal.ai img2vid ────────────────────────────────────────

    async def _call_fal_img2vid(self, prompt: str, image_url: str) -> str:
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"https://fal.run/{settings.fal_video_img2vid_model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "image_url": image_url,
                    "prompt": prompt,
                    "duration": 5,
                },
            )
            resp.raise_for_status()
            return resp.json()["video"]["url"]

    # ── ByteDance Seedance (img2vid, fal.ai 경유) ─────────────

    async def _call_seedance_img2vid(self, prompt: str, image_url: str) -> str:
        """Seedance는 fal.ai 호스팅을 쓰므로 fal 키를 그대로 사용한다.
        모델 경로(pro/lite·버전)는 SEEDANCE_VIDEO_MODEL로 교체할 수 있다."""
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"https://fal.run/{settings.seedance_video_model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "image_url": image_url,
                    "prompt": prompt,
                    "duration": settings.seedance_video_duration,
                },
            )
            resp.raise_for_status()
            return resp.json()["video"]["url"]

    # ── Google Veo (img2vid, 키프레임 gs:// URI 전달) ─────────

    async def _call_veo(
        self, positive: str,
        keyframe_gs_url: str = "", uid: str = "", content_id: str = "",
    ) -> str:

        # 1. Google GenAI 공유 클라이언트 (Vertex AI 모드)
        from app.shared.vertex_ai_service import _ensure_genai_init
        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")

        # 2. 결과 영상 저장 위치 설정
        gcs_folder_path = f"media/videos/{uid}/{content_id}/"
        target_gcs_uri = f"gs://{settings.gcs_bucket_name}/{gcs_folder_path}"

        # 3. 비디오 생성 설정 조립
        config_params = {
            "aspect_ratio": "9:16",
            "duration_seconds": 4,
            "output_gcs_uri": target_gcs_uri, # GCS 직접 저장 (로컬 다운로드 차단)
            "person_generation": "allow_adult",
        }

        # 4. 이미지 입력 객체 생성 (★ 최종 수정: Veo 백엔드가 직접 읽을 수 있도록 순수 dict로 전달합니다)
        image_input = None
        if keyframe_gs_url:
            image_input = {
                "gcs_uri": keyframe_gs_url,
                "mime_type": "image/png"  # GCS에 저장된 실제 이미지 확장자에 맞게 설정 (e.g., image/jpeg, image/png)
            }

        # 5. 비동기(aio) 모델 호출 실행 (여기까지는 기존과 동일)
        operation = await client.aio.models.generate_videos(
            model=settings.veo_model,
            prompt=positive,
            image=image_input,
            config=config_params,
        )

        # ========================================================
        # 6. ★ 수정: 'operation.result()' 대신 비동기 폴링 루프 사용
        # ========================================================
        logger.debug(f"🎬 Veo video generation job started (Operation ID: {operation.name})")
        
        while not operation.done:
            # 비디오 생성은 시간이 걸리므로 15초 간격으로 폴링합니다.
            await asyncio.sleep(15)
            
            # ★ 수정: name= 키워드를 제거하고 operation 객체를 직접 대입합니다.
            operation = await client.aio.operations.get(operation)
            logger.debug(f"⏳ Generating video... (done: {operation.done})")

        # 7. 에러 처리 및 최종 결과 반환
        if operation.error:
            raise Exception(f"Veo video generation failed: {operation.error}")

        # 작업이 완료되면 operation.response 내부에 결과 데이터가 채워집니다.
        if operation.response and hasattr(operation.response, "generated_videos"):
            generated_video = operation.response.generated_videos[0]
            gs_video_url = generated_video.video.uri

            return gs_video_url
        
        raise Exception("Video job completed but no result URI was found.")
                        
    # ── Kling img2vid ─────────────────────────────────────────

    async def _call_kling_img2vid(self, prompt: str, image_url: str, uid: str = "", content_id: str = "") -> str:
        if not settings.kling_api_key or not settings.kling_secret_key:
            return await self._call_fal_kling_img2vid(prompt, image_url, uid, content_id)
        token = _kling_jwt(settings.kling_api_key, settings.kling_secret_key)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.klingai.com/v1/videos/image2video",
                headers=headers,
                json={
                    "model_name": settings.kling_model,
                    "image_url": image_url,
                    "prompt": prompt,
                    "cfg_scale": 0.5,
                    "mode": "std",
                    "duration": "5",
                },
            )
            resp.raise_for_status()
            task_id = resp.json()["data"]["task_id"]

        for _ in range(30):
            await asyncio.sleep(10)
            token = _kling_jwt(settings.kling_api_key, settings.kling_secret_key)
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.get(
                    f"https://api.klingai.com/v1/videos/image2video/{task_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                r.raise_for_status()
                data = r.json()["data"]
            if data["task_status"] == "succeed":
                return data["task_result"]["videos"][0]["url"]
            if data["task_status"] == "failed":
                raise ValueError(f"Kling img2vid failed: {data.get('task_status_msg', '')}")
        raise AppError("GENERATION_FAILED")

    async def _call_fal_kling_img2vid(self, prompt: str, image_url: str, uid: str = "", content_id: str = "") -> str:
        """Kling 직접 키 없을 때 fal.ai 경유 Kling video 생성."""
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"https://fal.run/{settings.fal_kling_model}",
                headers={"Authorization": f"Key {settings.fal_api_key}", "Content-Type": "application/json"},
                json={
                    "prompt": prompt,
                    "image_url": image_url,
                    "duration": "5",
                    "negative_prompt": "blur, distort, low quality, text, watermark, signature",
                    "cfg_scale": 0.5,
                },
            )
            resp.raise_for_status()
            video_url = resp.json()["video"]["url"]
        return video_url

    # ── Runway img2vid ────────────────────────────────────────

    async def _call_runway_img2vid(self, prompt: str, image_url: str, uid: str = "", content_id: str = "") -> str:
        if not settings.runway_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        headers = {
            "Authorization": f"Bearer {settings.runway_api_key}",
            "Content-Type": "application/json",
            "X-Runway-Version": "2024-11-06",
        }
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.dev.runwayml.com/v1/image_to_video",
                headers=headers,
                json={
                    "model": settings.runway_model,
                    "promptImage": image_url,
                    "promptText": prompt,
                    "ratio": "720:1280",
                    "duration": 5,
                },
            )
            resp.raise_for_status()
            task_id = resp.json()["id"]

        for _ in range(30):
            await asyncio.sleep(10)
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.get(
                    f"https://api.dev.runwayml.com/v1/tasks/{task_id}",
                    headers=headers,
                )
                r.raise_for_status()
                data = r.json()
            if data.get("status") == "SUCCEEDED":
                return data["output"][0]
            if data.get("status") == "FAILED":
                raise ValueError(f"Runway img2vid failed: {data.get('failure', '')}")
        raise AppError("GENERATION_FAILED")

    # ── Pika img2vid ──────────────────────────────────────────

    async def _call_pika_img2vid(self, prompt: str, image_url: str) -> str:
        if not settings.pika_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        headers = {
            "Authorization": f"Bearer {settings.pika_api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.pika.art/v2/generate/image-to-video",
                headers=headers,
                json={
                    "image": image_url,
                    "promptText": prompt,
                    "model": settings.pika_model,
                    "resolution": "720p",
                    "aspectRatio": "9:16",
                    "frameRate": 24,
                    "duration": 5,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            task_id = data.get("id") or data.get("task_id", "")

        for _ in range(30):
            await asyncio.sleep(10)
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.get(
                    f"https://api.pika.art/v2/tasks/{task_id}",
                    headers=headers,
                )
                r.raise_for_status()
                data = r.json()
            status = data.get("status", "").lower()
            if status in ("finished", "completed", "succeeded"):
                return data["video"]["url"]
            if status in ("failed", "error"):
                raise ValueError(f"Pika img2vid failed: {data.get('message', '')}")
        raise AppError("GENERATION_FAILED")

    # ── TTS 오디오 → 비디오 합성 ────────────────────────────────

    async def _merge_tts_audio(
        self,
        video_url: str,
        scene_data: dict,
        content_id: str,
        storage_path: str,
    ) -> str:
        """장면 대사를 캐릭터별 voice_profile로 합성해 등장 순서대로 이어붙인 뒤
        영상 길이에 맞춰 잘라내거나 무음 패딩하여 오디오 트랙으로 입힌다.
        대사가 없거나 합성/합치기에 실패하면 원본 video_url을 그대로 반환한다.

        **대사→목소리 배정은 여기서 계산하지 않는다.** 그건 game의 지식이고,
        game이 씬을 만들 때 이미 계산해 `display_scene.tts_configs`로 얹어 저장한다.
        예전에는 여기서 `GameService._compute_tts_configs`를 불렀는데, 그건 남의
        도메인 **private 메서드를 건너와 부르는 것**이었고 media→game 역참조를 만들어
        두 도메인을 서로 묶고 있었다. 같은 값을 이미 들고 있으므로 읽기만 한다."""
        from app.domains.media.services.tts_service import TTSService

        tts_configs = scene_data.get("tts_configs") or []
        if not tts_configs:
            # 대사가 없는 씬이면 정상이다. 있는데 비었다면 씬이 display_scene 없이
            # 저장된 경우라 조용히 소리가 빠지므로, 그 구분이 보이게 남긴다.
            if scene_data.get("dialogue"):
                logger.warning(
                    "scene has dialogue but no tts_configs — narration skipped (content=%s)",
                    content_id,
                )
            return video_url

        tts = TTSService()
        segments: list[np.ndarray] = []
        sr: Optional[int] = None
        gap: Optional[np.ndarray] = None
        for cfg in tts_configs:
            wav_bytes = await tts.synthesize(
                text=cfg["text"], tone=cfg["tone"], pitch=cfg["pitch"],
                speed=cfg["speed"], language=cfg["language"], gender=cfg["gender"],
                age_group=cfg["age_group"],
            )
            samples, file_sr = sf.read(io.BytesIO(wav_bytes), dtype="float32")
            if sr is None:
                sr = file_sr
                gap = np.zeros(int(sr * 0.3), dtype=np.float32)
            elif file_sr != sr:
                continue
            if segments:
                segments.append(gap)
            segments.append(samples)

        if not segments:
            return video_url

        audio_buf = io.BytesIO()
        sf.write(audio_buf, np.concatenate(segments), sr, format="WAV")
        return await self._mux_audio_into_video(video_url, audio_buf.getvalue(), storage_path)

    async def _mux_audio_into_video(self, video_url: str, audio_wav: bytes, storage_path: str) -> str:
        """video_url의 영상에 audio_wav를 오디오 트랙으로 입혀 Firebase Storage에 업로드한다.
        오디오는 apad + -t(영상 길이)로 영상 길이에 맞춰 무음 패딩/트림된다."""
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.get(video_url)
            resp.raise_for_status()
            video_bytes = resp.content

        output_bytes = await self._run_ffmpeg_mux(video_bytes, audio_wav)
        return await self._upload_to_storage(output_bytes, "video/mp4", storage_path)

    @staticmethod
    async def _run_ffmpeg_mux(video_bytes: bytes, audio_wav: bytes) -> bytes:
        import imageio_ffmpeg

        with tempfile.TemporaryDirectory() as tmpdir:
            video_path = os.path.join(tmpdir, "input.mp4")
            audio_path = os.path.join(tmpdir, "input.wav")
            output_path = os.path.join(tmpdir, "output.mp4")

            def _write_files():
                with open(video_path, "wb") as f:
                    f.write(video_bytes)
                with open(audio_path, "wb") as f:
                    f.write(audio_wav)

            await asyncio.to_thread(_write_files)

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            duration = await VideoGenService._probe_duration(ffmpeg_exe, video_path)

            from app.shared.ai_watermark import ffmpeg_metadata_args

            proc = await asyncio.create_subprocess_exec(
                ffmpeg_exe, "-y",
                "-i", video_path,
                "-i", audio_path,
                "-filter_complex", "[1:a]apad[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac",
                # 생성형 AI 표시 — 컨테이너 태그만 바꾸므로 재인코딩이 없다.
                *ffmpeg_metadata_args(),
                "-t", f"{duration:.3f}",
                output_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise ValueError(f"ffmpeg mux failed: {stderr.decode(errors='ignore')[:500]}")

            def _read_file():
                with open(output_path, "rb") as f:
                    return f.read()

            return await asyncio.to_thread(_read_file)

    @staticmethod
    async def _probe_duration(ffmpeg_exe: str, video_path: str) -> float:
        """ffmpeg -i 출력의 "Duration: HH:MM:SS.ss" 라인을 파싱해 영상 길이(초)를 반환."""
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_exe, "-i", video_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        stderr_text = stderr.decode(errors='ignore')

        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr_text)
        if not m:
            raise AppError("GENERATION_FAILED")
        h, mi, s = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s)

    # ── 유틸리티 ──────────────────────────────────────────────

    def _get_is_adult(self, content_id: str) -> bool:
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        return bool((pub_doc.to_dict() or {}).get("is_adult", False)) if pub_doc.exists else False
        
    async def _upload_to_storage(self, data: bytes, content_type: str, path: str = None) -> str:
        if path is None:
            path = f"videos/{uuid.uuid4().hex}"
        
        bucket_name = settings.gcs_bucket_name
        gcs_client = storage.Client()
        bucket = gcs_client.bucket(bucket_name)
        blob = bucket.blob(path)
        video_token = str(uuid.uuid4())
        blob.metadata = {"firebaseStorageDownloadTokens": video_token}
        blob.upload_from_string(data, content_type=content_type)
        encoded_path = quote(path, safe="")
        return (
            f"https://firebasestorage.googleapis.com/v0/b/{bucket_name}/o/"
            f"{encoded_path}?alt=media&token={video_token}"
        )

    async def _save_media_metadata(
        self,
        uid: str,
        url: str,
        scene_id: str,
        content_id: str,
        thumbnail_url: str = "",
        reference_model_ids: list[str] | None = None,
    ) -> str:
        media_id = uuid.uuid4().hex
        now = _now()
        metadata = {
            "uid": uid,
            "type": "video",
            "url": url,
            # 영상 한 편에 AI 축이 셋 겹친다: 키프레임 이미지 생성 → img2vid →
            # TTS 음성 합성 결합. 그 전부가 이 한 파일로 나간다.
            "ai_generated": True,
            "thumbnail_url": thumbnail_url,
            "scene_id": scene_id,
            "content_id": content_id,
            "character_id": "",
            "created_at": now,
            "expires_at": now + timedelta(days=14),
        }
        if reference_model_ids:
            metadata["reference_model_ids"] = reference_model_ids
        self.db.collection("media_library").document(media_id).set(metadata)
        return media_id

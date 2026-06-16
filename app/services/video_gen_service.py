"""
비디오 생성 서비스
- 장면 동영상: 10보석 (gameplay)
- 흐름: AI 프롬프트 생성 → 장면 키프레임 이미지 생성 → 이미지로 비디오 생성 (img2vid)
- 프로바이더: replicate, fal, veo, kling, runway, pika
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
import urllib.parse
import uuid
from typing import Optional

import httpx
import numpy as np
import replicate
import soundfile as sf
from datetime import datetime, timezone, timedelta
from google.cloud.firestore import Client

from app.core.config import get_settings
from app.models.image import ImageStyle, STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP, MAX_CHAR_REFS
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine
from app.services.prompt_gen_service import PromptGenService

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

    # ── 공개 진입점 ──────────────────────────────────────────

    async def generate(
        self,
        uid: str,
        session_id: str,
        scene_id: str,
        style: ImageStyle,
    ) -> dict:
        scene_data, content_id, layer2_state, session_data = self._fetch_scene(session_id)
        if not scene_data:
            raise ValueError("Scene data is empty")

        context_path = f"media/context/{content_id}/{scene_id}_video.json"
        context_bytes = json.dumps(scene_data, ensure_ascii=False, default=str).encode()
        await self._upload_to_storage(context_bytes, context_path, "application/json")

        try:
            tx = self.credit.apply_gem(
                uid=uid,
                amount=-SCENE_VIDEO_GEM_COST,
                rate=0,
                tx_type=TransactionType.SCENE_VIDEO_GEN,
                content_id=content_id,
            )
            gem_balance = tx["balance_after"]
        except ValueError:
            raise ValueError("Insufficient gem balance")

        storage_path = f"media/videos/{uid}/{content_id}/{scene_id}_{style.value}.mp4"

        try:
            # 1. AI 이미지+비디오 프롬프트 생성
            from app.services.image_gen_service import ImageGenService
            img_svc = ImageGenService(self.db)
            char_states = layer2_state.get("char_states", {})
            chars_info = img_svc._get_scene_chars_info(content_id, scene_data, char_states)
            image_positive, negative, video_prompt = await self.prompt_gen.scene_video_prompt(
                scene_data, chars_info, style,
                is_adult=self._get_is_adult(content_id),
                era=img_svc._get_era(content_id),
                world_state=layer2_state.get("world_state", {}),
            )

            # 2. 키프레임 이미지 생성 (장면 배경 및 썸네일)
            ref_urls = [c.get("base_image_url") for c in chars_info if c.get("base_image_url")][:MAX_CHAR_REFS]
            keyframe_url, keyframe_gs_url = await self._generate_keyframe(uid, content_id, image_positive, negative, style, ref_urls)

            # 3. 키프레임을 장면 배경으로 저장
            try:
                self.db.collection("gameSessions").document(session_id).update({
                    "current_scene.background_image_url": keyframe_url,
                })
            except Exception as _e:
                logger.warning(f"Failed to update background_image_url: {_e}")

            # 4. 키프레임 → 비디오 생성 (img2vid)
            video_url = await self._call_provider_img2vid(
                video_prompt, negative, style, keyframe_url,
                keyframe_gs_url=keyframe_gs_url, uid=uid, content_id=content_id,
            )

            # 5. 장면 대사 TTS 합성 → 비디오에 오디오 트랙으로 입히기
            try:
                video_url = await self._merge_tts_audio(
                    video_url, scene_data, content_id, layer2_state, session_data, storage_path,
                )
            except Exception as _ae:
                logger.warning(f"Failed to merge TTS audio into video: {_ae}")

            # async with httpx.AsyncClient(timeout=120) as client:
            #     resp = await client.get(video_url)
            #     resp.raise_for_status()
            #     video_bytes = resp.content

            # gs_url = await self._upload_to_storage(video_bytes, storage_path, "video/mp4")
            media_id = await self._save_media_metadata(
                uid=uid, url=video_url, scene_id=scene_id,
                content_id=content_id, thumbnail_url=keyframe_url,
            )
            logger.info(f"Scene video generated: {video_url}")
            return {
                "video_url": video_url,
                "thumbnail_url": keyframe_url,
                "gem_spent": SCENE_VIDEO_GEM_COST,
                "gem_balance": gem_balance,
                "style": style,
                "media_id": media_id,
            }

        except Exception as e:
            logger.error(f"Scene video generation failed: {e}")
            try:
                self.credit.apply_gem(
                    uid=uid, amount=SCENE_VIDEO_GEM_COST, rate=0,
                    tx_type=TransactionType.SCENE_VIDEO_GEN_REFUND,
                    content_id=content_id,
                )
            except Exception as re:
                logger.error(f"Gem refund failed: {re}")
            raise ValueError("Scene video generation failed. Gem has been refunded.")

    # ── 키프레임 이미지 생성 ──────────────────────────────────

    async def _generate_keyframe(
        self,
        uid: str,
        content_id: str,
        positive: str,
        negative: str,
        style: ImageStyle,
        ref_urls: list[str],
    ) -> tuple[str, str]:
        """키프레임 이미지 생성 → (https_url, gs_url) 반환."""
        from app.models.image import ImageTarget
        from app.services.image_gen_service import ImageGenService

        img_svc = ImageGenService(self.db)
        raw_url = await img_svc._call_provider(
            positive, negative, ImageTarget.SCENE, style, ref_urls=ref_urls or None
        )
        https_url = raw_url

        if raw_url.startswith("file://"):
            local_path = raw_url[7:]
            with open(local_path, "rb") as f:
                image_bytes = f.read()
            timestamp = int(datetime.now().timestamp())
            https_url = await img_svc._upload_bytes_to_storage(image_bytes, "image/png", f"media/keyframe/{uid}/{content_id}/{timestamp}.png")

        if not https_url.startswith("https://firebasestorage.googleapis.com"):
            # 외부 프로바이더(replicate/fal 등) URL은 gcs_uri로 변환할 수 없으므로
            # 이미지를 다운로드해 Firebase Storage에 재업로드한다 (Veo img2vid 등에서 사용).
            if raw_url.startswith("file://"):
                local_path = raw_url[7:]
                with open(local_path, "rb") as f:
                    image_bytes = f.read()
            else:
                async with httpx.AsyncClient(timeout=60) as client:
                    resp = await client.get(https_url)
                    resp.raise_for_status()
                    image_bytes = resp.content

            timestamp = int(datetime.now().timestamp())
            https_url = await img_svc._upload_bytes_to_storage(image_bytes, "image/png", f"media/keyframe/{uid}/{content_id}/{timestamp}.png")
            
            
        gs_url = self._firebase_url_to_gs(https_url)

        return https_url, gs_url

    @staticmethod
    def _firebase_url_to_gs(firebase_url: str) -> str:
        """Firebase Storage HTTPS URL → gs:// URI 변환."""
        # https://firebasestorage.googleapis.com/v0/b/{bucket}/o/{encoded_path}?...
        try:
            path_part = firebase_url.split("/o/")[1].split("?")[0]
            decoded = urllib.parse.unquote(path_part)
            bucket = firebase_url.split("/b/")[1].split("/o/")[0]
            return f"gs://{bucket}/{decoded}"
        except (IndexError, ValueError):
            return ""

    # ── img2vid 프로바이더 라우팅 ─────────────────────────────

    async def _call_provider_img2vid(
        self, prompt: str, negative: str, style: ImageStyle, image_url: str,
        keyframe_gs_url: str = "", uid: str = "", content_id: str = "",
    ) -> str:
        provider = settings.video_provider
        if not provider:
            raise ValueError("VIDEO_PROVIDER not configured")
        if provider == "replicate":
            return await self._call_replicate_img2vid(prompt, negative, image_url)
        if provider == "fal":
            return await self._call_fal_img2vid(prompt, negative, image_url)
        if provider == "veo":
            return await self._call_veo(prompt, negative, keyframe_gs_url, uid, content_id)
        if provider == "kling":
            return await self._call_kling_img2vid(prompt, negative, image_url, uid, content_id)
        if provider == "runway":
            return await self._call_runway_img2vid(prompt, negative, image_url, uid, content_id)
        if provider == "pika":
            return await self._call_pika_img2vid(prompt, negative, image_url)
        raise ValueError(f"Unknown VIDEO_PROVIDER: {provider}")

    # ── Replicate img2vid ──────────────────────────────────────

    async def _call_replicate_img2vid(self, prompt: str, negative: str, image_url: str) -> str:
        if not settings.replicate_api_token:
            raise ValueError("REPLICATE_API_TOKEN not configured")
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

    async def _call_fal_img2vid(self, prompt: str, negative: str, image_url: str) -> str:
        if not settings.fal_api_key:
            raise ValueError("FAL_API_KEY not configured")
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"https://fal.run/{settings.fal_video_img2vid_model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "image_url": image_url,
                    "prompt": prompt,
                    "negative_prompt": negative,
                    "duration": 5,
                },
            )
            resp.raise_for_status()
            return resp.json()["video"]["url"]

    # ── Google Veo (img2vid, 키프레임 gs:// URI 전달) ─────────

    async def _call_veo(
        self, positive: str, negative: str,
        keyframe_gs_url: str = "", uid: str = "", content_id: str = "",
    ) -> str:

        # 1. Google GenAI 공유 클라이언트 (Vertex AI 모드)
        from app.services.vertex_ai_service import _ensure_genai_init
        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")

        # 2. 결과 영상 저장 위치 설정
        gcs_folder_path = f"media/videos/{uid}/{content_id}/"
        target_gcs_uri = f"gs://{settings.gcs_bucket_name}/{gcs_folder_path}"

        # 3. 비디오 생성 설정 조립
        config_params = {
            "aspect_ratio": "9:16",
            "duration_seconds": 5,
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
        logger.debug(f"🎬 Veo 비디오 생성 작업 시작 (Operation ID: {operation.name})")
        
        while not operation.done:
            # 비디오 생성은 시간이 걸리므로 15초 간격으로 폴링합니다.
            await asyncio.sleep(15)
            
            # ★ 수정: name= 키워드를 제거하고 operation 객체를 직접 대입합니다.
            operation = await client.aio.operations.get(operation)
            logger.debug(f"⏳ 비디오 생성 중... (완료 여부: {operation.done})")

        # 7. 에러 처리 및 최종 결과 반환
        if operation.error:
            raise Exception(f"Veo 비디오 생성 실패: {operation.error}")

        # 작업이 완료되면 operation.response 내부에 결과 데이터가 채워집니다.
        if operation.response and hasattr(operation.response, "generated_videos"):
            generated_video = operation.response.generated_videos[0]
            gs_video_url = generated_video.video.uri

            # ========================================================
            # ★ 추가: 다운로드 없이, 주소 형태(gs 또는 http)에 상관없이 토큰 심기
            # ========================================================
            # 1) urlparse를 이용해 주소 구조 분석
            parsed_url = urllib.parse.urlparse(gs_video_url)
            video_blob_path = None

            if parsed_url.scheme == "gs":
                # 예: gs://bucket_name/media/videos/file.mp4 -> 'media/videos/file.mp4'
                video_blob_path = parsed_url.path.lstrip("/")
                
            elif parsed_url.scheme in ("http", "https"):
                if "storage.googleapis.com" in parsed_url.netloc:
                    # 예: https://storage.googleapis.com/bucket_name/media/videos/file.mp4
                    # path는 '/bucket_name/media/videos/file.mp4' 이므로 첫 번째 버킷명을 제외해야 합니다.
                    path_parts = parsed_url.path.lstrip("/").split("/", 1)
                    if len(path_parts) > 1:
                        video_blob_path = path_parts[1]  # 실제 파일 경로만 추출
                    else:
                        video_blob_path = path_parts[0]
                elif "firebasestorage.googleapis.com" in parsed_url.netloc:
                    # 이미 파이어베이스 주소인데 토큰만 갱신하는 경우를 대비한 예외 처리
                    if "/o/" in parsed_url.path:
                        fb_path = parsed_url.path.split("/o/")[1]
                        video_blob_path = urllib.parse.unquote(fb_path)
                else:
                    # 기타 일반 HTTP 경로일 경우 전체 패스를 경로로 시도
                    video_blob_path = parsed_url.path.lstrip("/")

            # 2) 파일 경로를 성공적으로 추출한 경우에만 토큰 발급 및 URL 조립 진행
            if video_blob_path:
                # GCS blob 객체 세팅
                bucket_name = get_settings().gcs_bucket_name
                client = storage.Client()
                bucket = client.bucket(bucket_name)
                blob = bucket.blob(video_blob_path)
                
                try:
                    # 새로운 UUID 토큰 생성 및 메타데이터 업데이트 (patch)
                    video_token = str(uuid.uuid4())
                    blob.metadata = {"firebaseStorageDownloadTokens": video_token}
                    blob.patch()  # 🔥 파일 본문 건드리지 않고 메타데이터만 원격 수정
                    
                    # 파이어베이스 스토리지 포맷으로 최종 HTTPS URL 조립
                    encoded_video_path = urllib.parse.quote(video_blob_path, safe="")
                    final_video_url = (
                        f"https://firebasestorage.googleapis.com/v0/b/"
                        f"{bucket_name}/o/"
                        f"{encoded_video_path}"
                        f"?alt=media&token={video_token}"
                    )
                except Exception as blob_e:
                    # 혹시 우리 버킷에 없는 완전히 외부에 저장된 HTTP 주소인 경우 patch가 실패하므로 예외 처리
                    logger.warning(f"GCS 원격 메타데이터 수정 실패(외부 URL 가능성): {blob_e}")
                    final_video_url = gs_video_url
            else:
                # 주소 해석에 실패한 경우 원래 주소 그대로 반환
                final_video_url = gs_video_url

            logger.info(f"Scene video generated with Firebase Token: {final_video_url}")
            return final_video_url
        
        raise Exception("비디오 작업은 완료되었으나, 결과 URI를 찾을 수 없습니다.")
                        
    # ── Kling img2vid ─────────────────────────────────────────

    async def _call_kling_img2vid(self, prompt: str, negative: str, image_url: str, uid: str = "", content_id: str = "") -> str:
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
                    "negative_prompt": negative,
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
                return await self._upload_video_to_firebase(data["task_result"]["videos"][0]["url"], uid, content_id)
            if data["task_status"] == "failed":
                raise ValueError(f"Kling img2vid failed: {data.get('task_status_msg', '')}")
        raise ValueError("Kling img2vid timed out")

    async def _call_fal_kling_img2vid(self, prompt: str, image_url: str, uid: str = "", content_id: str = "") -> str:
        """Kling 직접 키 없을 때 fal.ai 경유 Kling video 생성."""
        if not settings.fal_api_key:
            raise ValueError("FAL_API_KEY not configured (Kling fallback)")
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.post(
                f"https://fal.run/{settings.fal_kling_model}",
                headers={"Authorization": f"Key {settings.fal_api_key}", "Content-Type": "application/json"},
                json={
                    "prompt": prompt,
                    "image_url": image_url,
                    "duration": "5",
                    "negative_prompt": "blur, distort, and low quality",
                    "cfg_scale": 0.5,
                },
            )
            resp.raise_for_status()
            video_url = resp.json()["video"]["url"]
        return await self._upload_video_to_firebase(video_url, uid, content_id)

    # ── Runway img2vid ────────────────────────────────────────

    async def _call_runway_img2vid(self, prompt: str, negative: str, image_url: str, uid: str = "", content_id: str = "") -> str:
        if not settings.runway_api_key:
            raise ValueError("RUNWAY_API_KEY not configured")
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
                return await self._upload_video_to_firebase(data["output"][0], uid, content_id)
            if data.get("status") == "FAILED":
                raise ValueError(f"Runway img2vid failed: {data.get('failure', '')}")
        raise ValueError("Runway img2vid timed out")

    # ── Pika img2vid ──────────────────────────────────────────

    async def _call_pika_img2vid(self, prompt: str, negative: str, image_url: str) -> str:
        if not settings.pika_api_key:
            raise ValueError("PIKA_API_KEY not configured")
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
                    "negativePrompt": negative,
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
        raise ValueError("Pika img2vid timed out")

    # ── Firebase Storage 업로드 ───────────────────────────────────

    async def _upload_video_to_firebase(self, video_url: str, uid: str, content_id: str) -> str:
        """외부 URL에서 영상을 다운로드해 Firebase Storage에 영구 저장 후 HTTPS URL 반환."""
        async with httpx.AsyncClient(timeout=180) as http:
            resp = await http.get(video_url)
            resp.raise_for_status()
            video_bytes = resp.content

        video_blob_path = f"media/videos/{uid}/{content_id}/{uuid.uuid4().hex}.mp4"
        bucket_name = settings.gcs_bucket_name
        gcs_client = storage.Client()
        bucket = gcs_client.bucket(bucket_name)
        blob = bucket.blob(video_blob_path)
        video_token = str(uuid.uuid4())
        blob.metadata = {"firebaseStorageDownloadTokens": video_token}
        blob.upload_from_string(video_bytes, content_type="video/mp4")
        encoded_path = urllib.parse.quote(video_blob_path, safe="")
        return (
            f"https://firebasestorage.googleapis.com/v0/b/{bucket_name}/o/"
            f"{encoded_path}?alt=media&token={video_token}"
        )

    # ── TTS 오디오 → 비디오 합성 ────────────────────────────────

    async def _merge_tts_audio(
        self,
        video_url: str,
        scene_data: dict,
        content_id: str,
        layer2_state: dict,
        session_data: dict,
        storage_path: str,
    ) -> str:
        """장면 대사를 캐릭터별 voice_profile로 합성해 등장 순서대로 이어붙인 뒤
        영상 길이에 맞춰 잘라내거나 무음 패딩하여 오디오 트랙으로 입힌다.
        대사가 없거나 합성/합치기에 실패하면 원본 video_url을 그대로 반환한다."""
        from app.services.game_service import GameService
        from app.services.tts_service import TTSService

        priv_doc = self.db.collection("contents_private").document(content_id).get()
        priv_data = priv_doc.to_dict() if priv_doc.exists else {}

        game_svc = GameService(self.db)
        tts_configs = game_svc._compute_tts_configs(
            priv_data, layer2_state, scene_data, scene_data.get("dialogue") or [],
            player_nickname=session_data.get("player_nickname", ""),
            game_language=session_data.get("game_language", "ko"),
        )
        if not tts_configs:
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

        loop = asyncio.get_event_loop()
        output_bytes = await loop.run_in_executor(
            None, self._run_ffmpeg_mux, video_bytes, audio_wav,
        )
        return await self._upload_to_storage(output_bytes, "video/mp4", storage_path)

    @staticmethod
    def _run_ffmpeg_mux(video_bytes: bytes, audio_wav: bytes) -> bytes:
        import imageio_ffmpeg

        with tempfile.TemporaryDirectory() as tmpdir:
            video_path = os.path.join(tmpdir, "input.mp4")
            audio_path = os.path.join(tmpdir, "input.wav")
            output_path = os.path.join(tmpdir, "output.mp4")
            with open(video_path, "wb") as f:
                f.write(video_bytes)
            with open(audio_path, "wb") as f:
                f.write(audio_wav)

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            duration = VideoGenService._probe_duration(ffmpeg_exe, video_path)

            result = subprocess.run(
                [
                    ffmpeg_exe, "-y",
                    "-i", video_path,
                    "-i", audio_path,
                    "-filter_complex", "[1:a]apad[a]",
                    "-map", "0:v", "-map", "[a]",
                    "-c:v", "copy", "-c:a", "aac",
                    "-t", f"{duration:.3f}",
                    output_path,
                ],
                capture_output=True,
            )
            if result.returncode != 0:
                raise ValueError(f"ffmpeg mux failed: {result.stderr.decode(errors='ignore')[:500]}")

            with open(output_path, "rb") as f:
                return f.read()

    @staticmethod
    def _probe_duration(ffmpeg_exe: str, video_path: str) -> float:
        """ffmpeg -i 출력의 "Duration: HH:MM:SS.ss" 라인을 파싱해 영상 길이(초)를 반환."""
        result = subprocess.run(
            [ffmpeg_exe, "-i", video_path], capture_output=True, text=True,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
        if not m:
            raise ValueError("Failed to probe video duration")
        h, mi, s = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s)

    # ── 유틸리티 ──────────────────────────────────────────────

    def _fetch_scene(self, session_id: str) -> tuple[dict, str, dict, dict]:
        doc = self.db.collection("gameSessions").document(session_id).get()
        if not doc.exists:
            raise ValueError("Game session not found")
        data = doc.to_dict() or {}
        content_id = data.get("content_id", "")
        return (data.get("current_scene") or {}), content_id, (data.get("layer2_state") or {}), data

    def _get_is_adult(self, content_id: str) -> bool:
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        return bool((pub_doc.to_dict() or {}).get("is_adult", False)) if pub_doc.exists else False

    async def _upload_to_storage(self, data: bytes, content_type: str, path: str = None) -> str:
        from google.cloud import storage as gcs
        if path is None:
            path = f"videos/{uuid.uuid4().hex}"
        
        bucket_name = settings.gcs_bucket_name
        client = gcs.Client()
        bucket = client.bucket(bucket_name)

        bucket.blob(path).upload_from_string(data, content_type=content_type)
        encoded_path = urllib.parse.quote(path, safe="")
        token = str(uuid.uuid4())
        return (
            f"https://firebasestorage.googleapis.com/v0/b/"
            f"{bucket_name}/o/{encoded_path}?alt=media&token={token}"
        )

    async def _save_media_metadata(
        self,
        uid: str,
        url: str,
        scene_id: str,
        content_id: str,
        thumbnail_url: str = "",
    ) -> str:
        media_id = uuid.uuid4().hex
        now = _now()
        self.db.collection("media_library").document(media_id).set({
            "uid": uid,
            "type": "video",
            "url": url,
            "thumbnail_url": thumbnail_url,
            "scene_id": scene_id,
            "content_id": content_id,
            "character_id": "",
            "created_at": now,
            "expires_at": now + timedelta(hours=24),
        })
        return media_id

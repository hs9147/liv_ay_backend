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
import json
import logging
import time
import urllib.parse
import uuid

import httpx
import replicate
from datetime import datetime, timezone, timedelta
from google.cloud.firestore import Client

from app.core.config import get_settings
from app.models.image import ImageStyle, STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP, MAX_CHAR_REFS
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine
from app.services.prompt_gen_service import PromptGenService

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
        scene_data, content_id = self._fetch_scene(session_id)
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
            chars_info = self._get_scene_chars_info(content_id, scene_data)
            image_positive, negative, video_prompt = await self.prompt_gen.scene_video_prompt(
                scene_data, chars_info, style
            )

            # 2. 키프레임 이미지 생성 (장면 배경 및 썸네일)
            ref_urls = [c.get("base_image_url") for c in chars_info if c.get("base_image_url")][:MAX_CHAR_REFS]
            keyframe_url = await self._generate_keyframe(uid, content_id, image_positive, negative, style, ref_urls)

            # 3. 키프레임을 장면 배경으로 저장
            try:
                self.db.collection("gameSessions").document(session_id).update({
                    "current_scene.background_image_url": keyframe_url,
                })
            except Exception as _e:
                logger.warning(f"Failed to update background_image_url: {_e}")

            # 4. 키프레임 → 비디오 생성 (img2vid)
            video_url = await self._call_provider_img2vid(video_prompt, negative, style, keyframe_url, uid=uid, content_id=content_id)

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
    ) -> str:
        """키프레임 이미지 생성 → GCS URL 반환."""
        from app.models.image import ImageTarget
        from app.services.image_gen_service import ImageGenService

        img_svc = ImageGenService(self.db)
        raw_url = await img_svc._call_provider(
            positive, negative, ImageTarget.SCENE, style, ref_urls=ref_urls or None
        )

        if "firebasestorage.googleapis.com" in raw_url:
            return raw_url
        
        if raw_url.startswith("file://"):
            local_path = raw_url[7:]
            with open(local_path, "rb") as f:
                image_bytes = f.read()
        else:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.get(raw_url)
                resp.raise_for_status()
                image_bytes = resp.content

        path = f"media/keyframes/{uid}/{content_id}/{uuid.uuid4().hex}.jpg"
        return await self._upload_to_storage(image_bytes, "image/jpeg", path)

    # ── img2vid 프로바이더 라우팅 ─────────────────────────────

    async def _call_provider_img2vid(
        self, prompt: str, negative: str, style: ImageStyle, image_url: str,
        uid: str = "", content_id: str = "",
    ) -> str:
        provider = settings.video_provider
        if not provider:
            raise ValueError("VIDEO_PROVIDER not configured")
        if provider == "replicate":
            return await self._call_replicate_img2vid(prompt, negative, image_url)
        if provider == "fal":
            return await self._call_fal_img2vid(prompt, negative, image_url)
        if provider == "veo":
            # Veo는 현재 img2vid 미지원 — 텍스트 프롬프트로 fallback
            return await self._call_veo(prompt, negative, uid, content_id)
        if provider == "kling":
            return await self._call_kling_img2vid(prompt, negative, image_url)
        if provider == "runway":
            return await self._call_runway_img2vid(prompt, negative, image_url)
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
                },
            )
            resp.raise_for_status()
            return resp.json()["video"]["url"]

    # ── Google Veo (text2vid fallback) ────────────────────────
    async def _call_veo(self, positive: str, negative: str, uid: str, content_id: str) -> str:
        """비디오 바이너리 추출 없이, GCS에 다이렉트 저장 후 웹 URL만 반환."""
        import asyncio
        import uuid
        from google import genai
        from google.genai import types

        # 1. 고수준 SDK 클라이언트 초기화
        client = genai.Client(
            vertexai=True,
            project=settings.gcp_project_id,
            location=settings.vertex_ai_location or "us-central1"
        )

        # 2. 구글이 직접 영상을 저장할 GCS 목적지 주소 설정
        file_name = f"veo_{uuid.uuid4().hex}.mp4"
        gcs_folder_path = f"media/videos/{uid}/{content_id}/"
        
        # Veo는 지정한 GCS URI 프리픽스 하위에 결과물 파일을 직접 생성합니다.
        target_gcs_uri = f"gs://{settings.gcs_bucket_name}/{gcs_folder_path}"

        # 3. 비동기 영상 생성 요청 (output_gcs_uri 추가)
        operation = await client.aio.models.generate_videos(
            model=settings.veo_model,
            prompt=positive,
            config=types.GenerateVideosConfig(
                aspect_ratio="9:16",
                negative_prompt=negative,
                person_generation="allow_adult",
                output_gcs_uri=target_gcs_uri  # 이 한 줄로 로컬 다운로드/추출 과정이 원천 차단됩니다.
            )
        )

        # 4. 비동기 LRO 폴링
        while not operation.done:
            await asyncio.sleep(15)
            operation = await client.aio.operations.get(operation)

        if not operation.result or not operation.result.generated_videos:
            raise ValueError("Veo LRO completed but returned no video data")

        # 5. 구글이 생성 완료한 실제 파일의 GCS URI 획득
        # Veo가 폴더 내에 최종 생성한 정확한 파일 경로(gs://...)를 응답에서 추출합니다.
        generated_video = operation.result.generated_videos[0]
        final_gcs_uri = generated_video.video.uri 
        
        # 6. 중간 바이너리 추출 과정(save, open, read)을 통째로 생략하고 URL 주소만 변환
        # 주소 문자열 처리로만 최종 웹 URL을 빌드합니다.
        actual_path = final_gcs_uri.replace(f"gs://{settings.gcs_bucket_name}/", "")
        encoded_path = urllib.parse.quote(actual_path, safe="")
        
        # 프로젝트 환경에 맞춰 주소 리턴
        # 방법 A: GCS 퍼블릭 주소로 바로 접근할 경우 (버킷 권한이 열려있거나 Signed URL 사용 시)
        token = str(uuid.uuid4())
        gs_url = (
            f"https://firebasestorage.googleapis.com/v0/b/"
            f"{settings.gcs_bucket_name}/o/"
            f"{encoded_path}"
            f"?alt=media&token={token}"
        )

        
        # 방법 B: 자체 백엔드 도메인/CDN을 거쳐 서빙할 경우
        # result_url = f"{settings.base_url}/{actual_path}"

        return gs_url
        
    # ── Kling img2vid ─────────────────────────────────────────

    async def _call_kling_img2vid(self, prompt: str, negative: str, image_url: str) -> str:
        if not settings.kling_api_key or not settings.kling_secret_key:
            raise ValueError("KLING_API_KEY / KLING_SECRET_KEY not configured")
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
                return data["task_result"]["videos"][0]["url"]
            if data["task_status"] == "failed":
                raise ValueError(f"Kling img2vid failed: {data.get('task_status_msg', '')}")
        raise ValueError("Kling img2vid timed out")

    # ── Runway img2vid ────────────────────────────────────────

    async def _call_runway_img2vid(self, prompt: str, negative: str, image_url: str) -> str:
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
                return data["output"][0]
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

    # ── 유틸리티 ──────────────────────────────────────────────

    def _fetch_scene(self, session_id: str) -> tuple[dict, str]:
        doc = self.db.collection("gameSessions").document(session_id).get()
        if not doc.exists:
            raise ValueError("Game session not found")
        data = doc.to_dict() or {}
        return (data.get("current_scene") or {}), data.get("content_id", "")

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

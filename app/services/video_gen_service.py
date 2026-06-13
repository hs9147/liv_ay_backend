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
                scene_data, chars_info, style, is_adult=self._get_is_adult(content_id)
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

        webp_bytes = await img_svc._load_from_url(raw_url)
        https_url = await img_svc._save_to_storage(webp_bytes, uid, content_id, ImageTarget.SCENE, None, style)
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

    # ── Google Veo (img2vid, 키프레임 gs:// URI 전달) ─────────

    async def _call_veo(
        self, positive: str, negative: str,
        keyframe_gs_url: str = "", uid: str = "", content_id: str = "",
    ) -> str:
        import vertexai
        from vertexai.vision_models import VideoGenerationModel, Image
        
        project = settings.gcp_project_id
        location = settings.gcp_region
        model_name = settings.veo_model  # 예: "veo-2.0-generate-001"

        # 1. Vertex AI 초기화
        vertexai.init(project=project, location=location)

        # 2. 올바른 경로에서 비디오 생성 모델 로드
        model = VideoGenerationModel.from_pretrained(model_name)
        
        # 3. 저장될 GCS 목적지 주소 설정
        gcs_folder_path = f"media/videos/{uid}/{content_id}/"
        target_gcs_uri = f"gs://{settings.gcs_bucket_name}/{gcs_folder_path}"

        # 4. 동기 함수에 인자로 넘길 매개변수 딕셔너리 구성
        video_args = {
            "prompt": positive,
            "negative_prompt": negative,
            "aspect_ratio": "9:16",
            "duration_seconds": 8,
            "output_gcs_uri": target_gcs_uri,
        }

        # 5. 이미지 가이던스(Keyframe)가 있을 때만 top-level 'image' 파라미터로 주입
        if keyframe_gs_url:
            video_args["image"] = Image.load_from_file(keyframe_gs_url)

        # 6. 원래 사용하시던 안전한 비동기 executor 패턴 적용
        loop = asyncio.get_running_loop()
        
        try:
            # [Step A] 비동기 쓰레드에서 비디오 생성 작업(LRO) 시작
            operation = await loop.run_in_executor(
                None,
                lambda: model.generate_video(**video_args)
            )
            
            # [Step B] 영상이 완전히 구워질 때까지 비동기로 대기 (블로킹 방지)
            await loop.run_in_executor(
                None,
                lambda: operation.result()
            )
            
            return target_gcs_uri

        except Exception as e:
            logger.error(f"Veo video generation failed: {e}")
            raise e
                                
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

    def _get_is_adult(self, content_id: str) -> bool:
        pub_doc = self.db.collection("contents_public").document(content_id).get()
        return bool((pub_doc.to_dict() or {}).get("is_adult", False)) if pub_doc.exists else False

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

"""
비디오 생성 서비스
- 장면 동영상: 10보석 (gameplay)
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
from app.models.image import ImageStyle, STYLE_PROMPT_MAP, STYLE_NEGATIVE_MAP
from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine

logger = logging.getLogger(__name__)
settings = get_settings()

SCENE_VIDEO_GEM_COST = 10
VIDEO_WIDTH = 832
VIDEO_HEIGHT = 1216


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _kling_jwt(api_key: str, secret_key: str) -> str:
    """Kling AI HMAC-SHA256 JWT (표준 라이브러리만 사용)."""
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

    # ── 공개 진입점 ──────────────────────────────────────────

    async def generate(
        self,
        uid: str,
        session_id: str,
        scene_id: str,
        style: ImageStyle,
    ) -> dict:
        scene_data, content_id = self._fetch_scene(session_id)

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
            positive, negative = self._build_scene_prompt(scene_data, style)
            video_url = await self._call_provider(positive, negative, style)

            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.get(video_url)
                resp.raise_for_status()
                video_bytes = resp.content

            gs_url = await self._upload_to_storage(video_bytes, storage_path, "video/mp4")
            media_id = await self._save_media_metadata(
                uid=uid, url=gs_url, scene_id=scene_id,
                content_id=content_id, context_path=context_path,
            )
            logger.info(f"Scene video generated: {gs_url}")
            return {
                "video_url": gs_url,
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

    # ── 프로바이더 라우팅 ─────────────────────────────────────

    async def _call_provider(self, positive: str, negative: str, style: ImageStyle) -> str:
        provider = settings.video_provider
        if not provider:
            raise ValueError("VIDEO_PROVIDER not configured")
        if provider == "replicate":
            return await self._call_replicate(positive, negative, style)
        if provider == "fal":
            return await self._call_fal(positive, negative, style)
        if provider == "veo":
            return await self._call_veo(positive, negative)
        if provider == "kling":
            return await self._call_kling(positive, negative)
        if provider == "runway":
            return await self._call_runway(positive, negative)
        if provider == "pika":
            return await self._call_pika(positive, negative)
        raise ValueError(f"Unknown VIDEO_PROVIDER: {provider}")

    def _replicate_model(self, style: ImageStyle) -> str:
        return {
            ImageStyle.ANIME:          settings.video_model_anime,
            ImageStyle.WEBTOON:        settings.video_model_webtoon,
            ImageStyle.SEMI_REALISTIC: settings.video_model_semi_realistic,
            ImageStyle.REALISTIC:      settings.video_model_realistic,
        }.get(style, settings.video_model_anime)

    def _fal_model(self, style: ImageStyle) -> str:
        return {
            ImageStyle.ANIME:          settings.fal_video_model_anime,
            ImageStyle.WEBTOON:        settings.fal_video_model_webtoon,
            ImageStyle.SEMI_REALISTIC: settings.fal_video_model_semi_realistic,
            ImageStyle.REALISTIC:      settings.fal_video_model_realistic,
        }.get(style, settings.fal_video_model_anime)

    # ── Replicate ─────────────────────────────────────────────

    async def _call_replicate(self, positive: str, negative: str, style: ImageStyle) -> str:
        if not settings.replicate_api_token:
            raise ValueError("REPLICATE_API_TOKEN not configured")
        model = self._replicate_model(style)
        try:
            client = replicate.Client(api_token=settings.replicate_api_token)
            output = client.run(
                model,
                input={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "width": VIDEO_WIDTH,
                    "height": VIDEO_HEIGHT,
                    "num_frames": 24,
                    "num_inference_steps": 40,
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
            logger.exception("Replicate video failed")
            raise ValueError(f"Replicate video error: {e}")

    # ── fal.ai ────────────────────────────────────────────────

    async def _call_fal(self, positive: str, negative: str, style: ImageStyle) -> str:
        if not settings.fal_api_key:
            raise ValueError("FAL_API_KEY not configured")
        model = self._fal_model(style)
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(
                f"https://fal.run/{model}",
                headers={"Authorization": f"Key {settings.fal_api_key}"},
                json={
                    "prompt": positive,
                    "negative_prompt": negative,
                    "width": VIDEO_WIDTH,
                    "height": VIDEO_HEIGHT,
                },
            )
            resp.raise_for_status()
            return resp.json()["video"]["url"]

    # ── Google Veo (Vertex AI) ────────────────────────────────

    async def _call_veo(self, positive: str, negative: str) -> str:
        import google.auth
        import google.auth.transport.requests as ga_requests

        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        creds.refresh(ga_requests.Request())

        location = settings.vertex_ai_location or "us-central1"
        base = f"https://{location}-aiplatform.googleapis.com/v1"
        predict_url = (
            f"{base}/projects/{settings.gcp_project_id}/locations/{location}"
            f"/publishers/google/models/{settings.veo_model}:predictLongRunning"
        )
        auth_headers = {
            "Authorization": f"Bearer {creds.token}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                predict_url,
                headers=auth_headers,
                json={
                    "instances": [{"prompt": positive}],
                    "parameters": {
                        "aspectRatio": "9:16",
                        "negativePrompt": negative,
                        "durationSeconds": 8,
                        "sampleCount": 1,
                    },
                },
            )
            resp.raise_for_status()
            op_name = resp.json().get("name", "")

        poll_url = f"{base}/{op_name}"
        for _ in range(30):
            await asyncio.sleep(10)
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.get(poll_url, headers=auth_headers)
                r.raise_for_status()
                data = r.json()
            if data.get("done"):
                encoded = (
                    (data.get("response") or {})
                    .get("predictions", [{}])[0]
                    .get("bytesBase64Encoded")
                )
                if not encoded:
                    raise ValueError("Veo returned no video data")
                video_bytes = base64.b64decode(encoded)
                path = f"media/videos/veo_{uuid.uuid4().hex}.mp4"
                return await self._upload_to_storage(video_bytes, path, "video/mp4")
        raise ValueError("Veo LRO timed out")

    # ── Kling AI ──────────────────────────────────────────────

    async def _call_kling(self, positive: str, negative: str) -> str:
        if not settings.kling_api_key or not settings.kling_secret_key:
            raise ValueError("KLING_API_KEY / KLING_SECRET_KEY not configured")

        token = _kling_jwt(settings.kling_api_key, settings.kling_secret_key)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.klingai.com/v1/videos/text2video",
                headers=headers,
                json={
                    "model_name": settings.kling_model,
                    "prompt": positive,
                    "negative_prompt": negative,
                    "cfg_scale": 0.5,
                    "mode": "std",
                    "aspect_ratio": "9:16",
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
                    f"https://api.klingai.com/v1/videos/text2video/{task_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                r.raise_for_status()
                data = r.json()["data"]
            if data["task_status"] == "succeed":
                return data["task_result"]["videos"][0]["url"]
            if data["task_status"] == "failed":
                raise ValueError(f"Kling task failed: {data.get('task_status_msg', '')}")
        raise ValueError("Kling task timed out")

    # ── Runway ML ─────────────────────────────────────────────

    async def _call_runway(self, positive: str, negative: str) -> str:
        if not settings.runway_api_key:
            raise ValueError("RUNWAY_API_KEY not configured")
        headers = {
            "Authorization": f"Bearer {settings.runway_api_key}",
            "Content-Type": "application/json",
            "X-Runway-Version": "2024-11-06",
        }

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.dev.runwayml.com/v1/text_to_video",
                headers=headers,
                json={
                    "model": settings.runway_model,
                    "promptText": positive,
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
            status = data.get("status", "")
            if status == "SUCCEEDED":
                return data["output"][0]
            if status == "FAILED":
                raise ValueError(f"Runway task failed: {data.get('failure', '')}")
        raise ValueError("Runway task timed out")

    # ── Pika Labs ─────────────────────────────────────────────

    async def _call_pika(self, positive: str, negative: str) -> str:
        if not settings.pika_api_key:
            raise ValueError("PIKA_API_KEY not configured")
        headers = {
            "Authorization": f"Bearer {settings.pika_api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.pika.art/v2/generate/text-to-video",
                headers=headers,
                json={
                    "promptText": positive,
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
                raise ValueError(f"Pika task failed: {data.get('message', '')}")
        raise ValueError("Pika task timed out")

    # ── 유틸리티 ──────────────────────────────────────────────

    def _fetch_scene(self, session_id: str) -> tuple[dict, str]:
        doc = self.db.collection("gameSessions").document(session_id).get()
        if not doc.exists:
            raise ValueError("Game session not found")
        data = doc.to_dict() or {}
        return (data.get("current_scene") or {}), data.get("content_id", "")

    def _build_scene_prompt(self, scene_data: dict, style: ImageStyle) -> tuple[str, str]:
        parts = [STYLE_PROMPT_MAP.get(style, "")]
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
        return ", ".join(p for p in parts if p), STYLE_NEGATIVE_MAP.get(style, "")

    async def _upload_to_storage(self, data: bytes, path: str, content_type: str) -> str:
        from google.cloud import storage as gcs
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
        context_path: str,
    ) -> str:
        media_id = uuid.uuid4().hex
        now = _now()
        self.db.collection("media_library").document(media_id).set({
            "uid": uid,
            "type": "video",
            "url": url,
            "scene_id": scene_id,
            "content_id": content_id,
            "character_id": "",
            "context_path": context_path,
            "created_at": now,
            "expires_at": now + timedelta(hours=24),
        })
        return media_id

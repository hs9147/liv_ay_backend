"""3D 외부 계약: durable queue, FAL, 제한된 다운로드, GLB 검증.

submit은 HTTP 클라이언트 재시도를 하지 않는다. 응답이 유실됐으면 서버가 요청을
받았는지 알 수 없어 새 유료 생성을 해서는 안 된다.
"""
import asyncio
import base64
import io
import json
import re
import struct
import uuid
from urllib.parse import unquote, urlparse, quote

import google.auth
import httpx
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage
from google.api_core.exceptions import PreconditionFailed
from google.api_core.retry import Retry
from PIL import Image

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.internal_auth import INTERNAL_AUDIENCE

MAX_GLB_BYTES = 128 * 1024 * 1024
MAX_SOURCE_BYTES = 16 * 1024 * 1024
RENDER_VERSION = "views-v1"


async def store_asset(data: bytes, content_type: str, path: str) -> str:
    """불변 경로에 한 번만 저장한다. worker 재전송 때 기존 다운로드 토큰을 유지한다."""
    def store():
        bucket = storage.Client().bucket(get_settings().gcs_bucket_name)
        blob = bucket.get_blob(path, timeout=30)
        if blob is None:
            blob = bucket.blob(path)
            blob.metadata = {"firebaseStorageDownloadTokens": str(uuid.uuid4())}
            try:
                blob.upload_from_string(data, content_type=content_type, if_generation_match=0,
                                        timeout=30, retry=Retry(deadline=45))
            except PreconditionFailed:
                blob = bucket.get_blob(path, timeout=30)
        token = (blob.metadata or {}).get("firebaseStorageDownloadTokens") if blob else None
        if not token:
            raise AppError("MODEL3D_STORAGE_METADATA_INVALID")
        return (f"https://firebasestorage.googleapis.com/v0/b/{bucket.name}/o/"
                f"{quote(path, safe='')}?alt=media&token={token.split(',')[0]}")
    return await asyncio.to_thread(store)


def source_object_path(url: str, bucket: str) -> str:
    parsed = urlparse(url)
    prefix = f"/v0/b/{bucket}/o/"
    if (parsed.scheme != "https" or parsed.netloc != "firebasestorage.googleapis.com"
            or not parsed.path.startswith(prefix)):
        raise AppError("MODEL3D_SOURCE_NOT_STORED")
    path = unquote(parsed.path[len(prefix):])
    if not path.startswith("image/") or ".." in path.split("/"):
        raise AppError("MODEL3D_SOURCE_NOT_STORED")
    return path


def read_source_png(url: str) -> bytes:
    settings = get_settings()
    path = source_object_path(url, settings.gcs_bucket_name)
    blob = storage.Client().bucket(settings.gcs_bucket_name).get_blob(path)
    if blob is None or not blob.size or blob.size > MAX_SOURCE_BYTES:
        raise AppError("MODEL3D_INVALID_SOURCE")
    raw = blob.download_as_bytes(if_generation_match=blob.generation, timeout=30)
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > 16_000_000:
                raise AppError("MODEL3D_INVALID_SOURCE")
            image = image.convert("RGBA")
            image.thumbnail((2048, 2048))
            output = io.BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AppError("MODEL3D_INVALID_SOURCE") from exc


def validate_glb(data: bytes) -> dict:
    """GLB2만 허용하고 외부 파일/URL 참조를 막는다 (Blender import 전)."""
    if len(data) < 20 or len(data) > MAX_GLB_BYTES:
        raise AppError("MODEL3D_INVALID_GLB")
    magic, version, length = struct.unpack_from("<4sII", data)
    if magic != b"glTF" or version != 2 or length != len(data):
        raise AppError("MODEL3D_INVALID_GLB")
    offset, document, binary_size = 12, None, 0
    while offset < len(data):
        if offset + 8 > len(data):
            raise AppError("MODEL3D_INVALID_GLB")
        size, kind = struct.unpack_from("<II", data, offset)
        offset += 8
        if size % 4 or offset + size > len(data):
            raise AppError("MODEL3D_INVALID_GLB")
        if document is None:
            if kind != 0x4E4F534A or size > 8 * 1024 * 1024:
                raise AppError("MODEL3D_INVALID_GLB")
            try:
                document = json.loads(data[offset:offset + size])
            except (ValueError, UnicodeDecodeError) as exc:
                raise AppError("MODEL3D_INVALID_GLB") from exc
        elif kind == 0x004E4942:
            binary_size += size
        offset += size
    if (not isinstance(document, dict) or not isinstance(document.get("asset"), dict)
            or document["asset"].get("version") != "2.0"):
        raise AppError("MODEL3D_INVALID_GLB")
    # 모든 uri를 거부한다. 텍스처·버퍼는 GLB BIN chunk에 들어 있어야 한다.
    def check(value):
        if isinstance(value, dict):
            if "uri" in value:
                raise AppError("MODEL3D_EXTERNAL_RESOURCE")
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
    check(document)
    meshes = document.get("meshes", [])
    if not isinstance(meshes, list) or not meshes or not binary_size:
        raise AppError("MODEL3D_INVALID_GLB")
    return {"bytes": len(data), "meshes": len(meshes), "binary_bytes": binary_size}


def queue_url(url: str, model: str, request_id: str) -> str:
    parsed = urlparse(url)
    prefix = f"/{model}/requests/{request_id}"
    if (parsed.scheme != "https" or parsed.netloc != "queue.fal.run"
            or parsed.path not in (prefix, prefix + "/response", prefix + "/status")):
        raise AppError("MODEL3D_INVALID_PROVIDER_RESPONSE")
    return url


class FalModel3D:
    def __init__(self, model: str):
        if not re.fullmatch(r"fal-ai/[a-zA-Z0-9_-]+", model):
            raise AppError("MODEL3D_INVALID_PROVIDER_CONFIG")
        self.model = model
        key = get_settings().fal_api_key
        if not key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        self.headers = {"Authorization": f"Key {key}"}

    async def submit(self, png: bytes, resolution: int, seed: int) -> dict:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.post(
                f"https://queue.fal.run/{self.model}", headers=self.headers,
                json={"image_url": "data:image/png;base64," + base64.b64encode(png).decode(),
                      "resolution": str(resolution), "seed": seed,
                      "decimation_target": 50000, "texture_size": "2048", "remesh": True},
            )
        response.raise_for_status()
        result = response.json()
        request_id = result.get("request_id", "")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", request_id):
            raise AppError("MODEL3D_INVALID_PROVIDER_RESPONSE")
        return {"provider_request_id": request_id,
                "provider_status_url": queue_url(result["status_url"], self.model, request_id),
                "provider_response_url": queue_url(result["response_url"], self.model, request_id)}

    async def status(self, job: dict) -> str:
        url = queue_url(job["provider_status_url"], self.model, job["provider_request_id"])
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url, headers=self.headers)
        response.raise_for_status()
        return response.json()["status"]

    async def result(self, job: dict) -> dict:
        url = queue_url(job["provider_response_url"], self.model, job["provider_request_id"])
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url, headers=self.headers)
        response.raise_for_status()
        return response.json()


async def download_glb(url: str) -> bytes:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.port not in (None, 443)
            or parsed.username or parsed.password
            or not (host == "fal.media" or host.endswith(".fal.media"))):
        raise AppError("MODEL3D_INVALID_DOWNLOAD_URL")
    data = bytearray()
    async with httpx.AsyncClient(timeout=120, follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            if int(response.headers.get("content-length", 0)) > MAX_GLB_BYTES:
                raise AppError("MODEL3D_FILE_TOO_LARGE")
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_GLB_BYTES:
                    raise AppError("MODEL3D_FILE_TOO_LARGE")
    return bytes(data)


async def enqueue_model3d(job_id: str, *, resume: bool = False) -> None:
    settings = get_settings()
    if not settings.model3d_worker_url or not settings.internal_caller_sa_name:
        raise AppError("MODEL3D_WORKER_NOT_CONFIGURED")
    parsed = urlparse(settings.model3d_worker_url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".run.app"):
        raise AppError("MODEL3D_WORKER_NOT_CONFIGURED")
    # Cloud Tasks의 이름 중복 방지는 생성 요청 재시도에도 적용된다.
    task_id = job_id + ("-" + uuid.uuid4().hex if resume else "")
    parent = (f"projects/{settings.gcp_project_id}/locations/{settings.gcp_region}"
              f"/queues/{settings.model3d_queue}")
    task = {"name": f"{parent}/tasks/{task_id}", "dispatchDeadline": "900s",
            "httpRequest": {"httpMethod": "POST",
                            "url": settings.model3d_worker_url.rstrip("/") + f"/internal/model3d/{job_id}",
                            "oidcToken": {"serviceAccountEmail":
                                f"{settings.internal_caller_sa_name}@{settings.gcp_project_id}.iam.gserviceaccount.com",
                                          "audience": INTERNAL_AUDIENCE}}}

    def create():
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        with AuthorizedSession(credentials) as session:
            response = session.post(f"https://cloudtasks.googleapis.com/v2/{parent}/tasks",
                                    json={"task": task}, timeout=30)
            if response.status_code != 409:
                response.raise_for_status()
    await asyncio.to_thread(create)

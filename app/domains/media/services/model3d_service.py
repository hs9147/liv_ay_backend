"""이미지 → GLB → 검수용 렌더 → 승인된 캐릭터 참조.

Firestore 문서는 외부 submit보다 먼저 남긴다. submit 응답을 잃으면
submission_unknown으로 멈추고 기존 FAL request_id로만 복구할 수 있다.
Cloud Tasks 재전송은 동일 작업을 이어서 실행하며 새 유료 요청을 만들지 않는다.
"""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore, storage

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.media.services.model3d_io import (
    FalModel3D, RENDER_VERSION, download_glb, enqueue_model3d, read_source_png,
    source_object_path, validate_glb,
    store_asset,
)
from app.models.model3d import CharacterModel3DRequest
from app.domains.media.services.model3d_client import (
    CLIENT_RENDER_VERSION, CLIENT_MAX_GLB_BYTES, validate_render_bundle,
)
from app.shared.media_storage import delete_prefix

logger = logging.getLogger(__name__)
JOBS = "character_models_3d"
BINDINGS = "character_model_3d_bindings"
VIEWS = ("front", "left", "back", "right")


def now():
    return datetime.now(timezone.utc)


def binding_id(content_id: str, character_id: str) -> str:
    return hashlib.sha256(json.dumps([content_id, character_id]).encode()).hexdigest()


class Model3DRetry(Exception):
    """Cloud Tasks가 같은 request_id를 이어서 처리해야 하는 일시적 실패."""


class CharacterModel3DService:
    def __init__(self, db):
        self.db = db

    def _authorize(self, content_id, uid, is_admin):
        if is_admin:
            return
        public = self.db.collection("contents_public").document(content_id).get()
        if not public.exists:
            raise AppError("CONTENT_NOT_FOUND")
        if (public.to_dict() or {}).get("author_uid") != uid:
            raise AppError("ACCESS_DENIED")

    def _source(self, content_id: str, character_id: str, uid: str, is_admin: bool):
        public = self.db.collection("contents_public").document(content_id).get()
        private = self.db.collection("contents_private").document(content_id).get()
        if not public.exists or not private.exists:
            raise AppError("CONTENT_NOT_FOUND")
        author = (public.to_dict() or {}).get("author_uid")
        if not is_admin and author != uid:
            raise AppError("ACCESS_DENIED")
        char = next((c for c in (private.to_dict() or {}).get("characters", [])
                     if c.get("character_id") == character_id), None)
        if not char:
            raise AppError("CHARACTER_NOT_FOUND")
        source = (char.get("static") or {}).get("base_image_url")
        if not source or not author:
            raise AppError("CHARACTER_IMAGE_REQUIRED")
        return source, author

    def _ref(self, job_id):
        # 문서 경로를 외부에서 주입할 수 없게 한 형태만 받는다.
        if len(job_id) != 64 or any(c not in "0123456789abcdef" for c in job_id):
            raise AppError("MODEL3D_NOT_FOUND")
        return self.db.collection(JOBS).document(job_id)

    def _job(self, job_id):
        snapshot = self._ref(job_id).get()
        if not snapshot.exists:
            raise AppError("MODEL3D_NOT_FOUND")
        return snapshot.to_dict() or {}

    def _current(self, job):
        try:
            source, author = self._source(job["content_id"], job["character_id"], job["uid"], False)
            return source == job["source_image_url"] and author == job["uid"]
        except AppError:
            return False

    def get(self, job_id, uid, is_admin=False):
        job = self._job(job_id)
        self._authorize(job["content_id"], uid, is_admin)
        return self._public(job_id, job)

    def _public(self, job_id, job):
        fields = ("status", "content_id", "character_id", "resolution", "seed", "model_url",
                  "renders", "stats", "error_code", "provider_request_id", "created_at", "updated_at",
                  "renderer", "render_version", "model_sha256", "render_origin")
        result = {key: job[key] for key in fields if key in job}
        result.update(job_id=job_id, source_current=self._current(job), ai_generated=True)
        return result

    async def create(self, uid, request: CharacterModel3DRequest, *, is_admin=False):
        settings = get_settings()
        # 사용자 가격·상한이 정해질 때까지는 관리자 운영 API로 제공한다.
        if not is_admin:
            raise AppError("ACCESS_DENIED")
        if not settings.model3d_enabled:
            raise AppError("MODEL3D_DISABLED")
        if settings.model3d_renderer == "blender" and (
                not settings.model3d_worker_url or not settings.internal_caller_sa_name):
            raise AppError("MODEL3D_WORKER_NOT_CONFIGURED")
        if not settings.fal_api_key:
            raise AppError("PROVIDER_NOT_CONFIGURED")
        source, author = self._source(request.content_id, request.character_id, uid, is_admin)
        source_object_path(source, settings.gcs_bucket_name)
        version = CLIENT_RENDER_VERSION if settings.model3d_renderer == "client" else RENDER_VERSION
        identity = [request.content_id, request.character_id, source, settings.model3d_fal_model,
                    request.resolution, request.seed, version]
        job_id = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        ref = self._ref(job_id)
        job = {"uid": author, "requested_by": uid, "content_id": request.content_id,
               "character_id": request.character_id, "source_image_url": source,
               "provider_model": settings.model3d_fal_model, "resolution": request.resolution,
               "seed": request.seed, "render_version": version,
               "renderer": settings.model3d_renderer, "status": "pending",
               "created_at": now(), "updated_at": now(), "attempts": 0}
        try:
            ref.create(job)
        except AlreadyExists:
            job = self._job(job_id)
        if job["status"] == "pending" and not job.get("queued_at"):
            if job.get("renderer") == "client":
                return await self.advance(job_id, uid, is_admin=is_admin)
            try:
                await enqueue_model3d(job_id)
            except Exception as exc:
                raise AppError("MODEL3D_QUEUE_UNAVAILABLE", job_id=job_id) from exc
            ref.update({"queued_at": now()})
        return self._public(job_id, self._job(job_id))

    async def advance(self, job_id, uid, *, is_admin=False):
        """명시적인 POST만 진행시킨다. GET은 외부 호출/유료 submit을 하지 않는다."""
        job = self._job(job_id)
        self._authorize(job["content_id"], uid, is_admin)
        if job.get("renderer") != "client":
            raise AppError("MODEL3D_CLIENT_RENDER_REQUIRED")
        if job["status"] == "pending" and not is_admin:
            # 생성 접수 실패 뒤 pending인 유료 요청은 관리자만 다시 접수할 수 있다.
            raise AppError("ACCESS_DENIED")
        if not get_settings().model3d_enabled:
            raise AppError("MODEL3D_DISABLED")
        try:
            await self.process(job_id)
        except Model3DRetry as exc:
            raise AppError("MODEL3D_IN_PROGRESS") from exc
        return self.get(job_id, uid, is_admin)

    def client_job(self, job_id, model_sha256, profile, uid, is_admin=False):
        job = self._job(job_id)
        self._authorize(job["content_id"], uid, is_admin)
        if (job.get("renderer") != "client" or profile != CLIENT_RENDER_VERSION
                or job.get("render_version") != profile):
            raise AppError("MODEL3D_RENDER_PROFILE_MISMATCH")
        if not self._current(job):
            raise AppError("MODEL3D_SOURCE_CHANGED")
        if not job.get("model_sha256") or job["model_sha256"] != model_sha256:
            raise AppError("MODEL3D_MODEL_CHANGED")
        if job["status"] not in ("awaiting_client_render", "ready"):
            raise AppError("MODEL3D_NOT_READY")
        return job

    async def read_client_model(self, job_id, uid, *, is_admin=False):
        job = self._job(job_id)
        job = self.client_job(job_id, job.get("model_sha256"), job.get("render_version"), uid, is_admin)

        def read():
            blob = storage.Client().bucket(get_settings().gcs_bucket_name).get_blob(job["model_path"])
            if not blob or not blob.size or blob.size > CLIENT_MAX_GLB_BYTES:
                raise AppError("MODEL3D_FILE_TOO_LARGE")
            data = blob.download_as_bytes(if_generation_match=blob.generation, timeout=60)
            if len(data) > CLIENT_MAX_GLB_BYTES or hashlib.sha256(data).hexdigest() != job["model_sha256"]:
                raise AppError("MODEL3D_MODEL_CHANGED")
            return data
        return await asyncio.to_thread(read)

    async def upload_client_renders(self, job_id, model_sha256, profile, data, uid, *, is_admin=False):
        self.client_job(job_id, model_sha256, profile, uid, is_admin)
        files = await asyncio.to_thread(validate_render_bundle, data)
        owner = uuid.uuid4().hex
        ref = self._ref(job_id)

        @firestore.transactional
        def claim(tx):
            job = ref.get(transaction=tx).to_dict() or {}
            if job.get("status") == "ready":
                return None  # 완료된 결과는 재업로드로 바꾸지 않는다.
            if job.get("status") != "awaiting_client_render":
                raise AppError("MODEL3D_NOT_READY")
            if job.get("lease_until") and job["lease_until"] > now():
                raise AppError("MODEL3D_IN_PROGRESS")
            tx.update(ref, {"lease_owner": owner, "lease_until": now() + timedelta(seconds=1000)})
            return job
        job = claim(self.db.transaction())
        if job is None:
            return self.get(job_id, uid, is_admin)
        try:
            digest = hashlib.sha256(data).hexdigest()
            prefix = f"model3d/{job['uid']}/{job['content_id']}/{job['character_id']}/{job_id}/renders/{digest}"
            renders = {}
            for name, raw in files.items():
                renders[name] = await store_asset(raw, "image/png", prefix + f"/{name}.png")
            # 중간 파일은 공개 참조에 연결하지 않는다. 8개 저장 및 원본 재검사 후 원자적으로 발행.
            self.client_job(job_id, model_sha256, profile, uid, is_admin)
            self._update(job_id, owner, {"status": "ready", "renders": renders,
                "render_origin": "client_unverified", "rendered_by": uid, "error_code": None})
        finally:
            self._update(job_id, owner, {"lease_owner": None, "lease_until": None})
        return self.get(job_id, uid, is_admin)

    async def resume(self, job_id, uid, *, is_admin=False):
        if not is_admin:
            raise AppError("ACCESS_DENIED")
        ref = self._ref(job_id)

        @firestore.transactional
        def reset(tx):
            snapshot = ref.get(transaction=tx)
            if not snapshot.exists:
                raise AppError("MODEL3D_NOT_FOUND")
            job = snapshot.to_dict()
            if job["status"] in ("submitting", "submission_unknown"):
                raise AppError("MODEL3D_SUBMISSION_UNCERTAIN")
            if job["status"] in ("deleting", "deleted"):
                raise AppError("MODEL3D_CANNOT_RESUME")
            if job.get("lease_until") and job["lease_until"] > now():
                raise AppError("MODEL3D_IN_PROGRESS")
            if job["status"] in ("ready", "awaiting_client_render"):
                return False
            if job["status"] != "pending" and not job.get("provider_request_id"):
                raise AppError("MODEL3D_CANNOT_RESUME")
            tx.update(ref, {"status": "rendering" if job.get("model_path") else (
                "generating" if job.get("provider_request_id") else "pending"),
                            "attempts": 0, "error_code": None, "updated_at": now()})
            return True
        if reset(self.db.transaction()):
            if self._job(job_id).get("renderer") == "client":
                return await self.advance(job_id, uid, is_admin=is_admin)
            await enqueue_model3d(job_id, resume=True)
        return self.get(job_id, uid, is_admin)

    async def recover(self, job_id, request_id, uid, *, is_admin=False):
        if not is_admin:
            raise AppError("ACCESS_DENIED")
        job = self._job(job_id)
        if job["status"] not in ("submitting", "submission_unknown"):
            raise AppError("MODEL3D_CANNOT_RECOVER")
        if job.get("lease_until") and job["lease_until"] > now():
            raise AppError("MODEL3D_IN_PROGRESS")
        # 기존 계정의 해당 모델 요청인지 FAL에서 확인한 다음만 연결한다.
        recovered = {"provider_request_id": request_id,
                     "provider_status_url": f"https://queue.fal.run/{job['provider_model']}/requests/{request_id}/status",
                     "provider_response_url": f"https://queue.fal.run/{job['provider_model']}/requests/{request_id}"}
        await FalModel3D(job["provider_model"]).status(recovered)
        ref = self._ref(job_id)

        @firestore.transactional
        def attach(tx):
            current = ref.get(transaction=tx).to_dict() or {}
            if current.get("status") not in ("submitting", "submission_unknown"):
                raise AppError("MODEL3D_CANNOT_RECOVER")
            if current.get("lease_until") and current["lease_until"] > now():
                raise AppError("MODEL3D_IN_PROGRESS")
            tx.update(ref, {**recovered, "status": "generating", "error_code": None,
                            "attempts": 0, "updated_at": now()})
        attach(self.db.transaction())
        if job.get("renderer") == "client":
            return await self.advance(job_id, uid, is_admin=is_admin)
        await enqueue_model3d(job_id, resume=True)
        return self.get(job_id, uid, is_admin)

    def apply(self, job_id, front_view, uid, *, is_admin=False):
        if front_view not in VIEWS:
            raise AppError("MODEL3D_INVALID_VIEW")
        ref = self._ref(job_id)

        @firestore.transactional
        def bind(tx):
            snapshot = ref.get(transaction=tx)
            if not snapshot.exists:
                raise AppError("MODEL3D_NOT_FOUND")
            job = snapshot.to_dict()
            if job["status"] != "ready":
                raise AppError("MODEL3D_NOT_READY")
            public = self.db.collection("contents_public").document(job["content_id"]).get(transaction=tx)
            private = self.db.collection("contents_private").document(job["content_id"]).get(transaction=tx)
            if not public.exists or not private.exists:
                raise AppError("CONTENT_NOT_FOUND")
            author = (public.to_dict() or {}).get("author_uid")
            if not is_admin and author != uid:
                raise AppError("ACCESS_DENIED")
            char = next((c for c in (private.to_dict() or {}).get("characters", [])
                         if c.get("character_id") == job["character_id"]), {})
            if author != job["uid"] or (char.get("static") or {}).get("base_image_url") != job["source_image_url"]:
                raise AppError("MODEL3D_SOURCE_CHANGED")
            if front_view not in job.get("renders", {}):
                raise AppError("MODEL3D_INVALID_VIEW")
            binding = {"job_id": job_id, "uid": author, "content_id": job["content_id"],
                       "character_id": job["character_id"], "source_image_url": job["source_image_url"],
                       "renders": job["renders"], "front_view": front_view,
                       "approved_by": uid, "approved_at": now(),
                       "render_origin": job.get("render_origin", "blender"),
                       "render_version": job.get("render_version")}
            target = self.db.collection(BINDINGS).document(binding_id(job["content_id"], job["character_id"]))
            tx.set(target, binding)
        bind(self.db.transaction())
        return {"job_id": job_id, "applied": True, "front_view": front_view}

    def clear_binding(self, content_id, character_id, uid, *, is_admin=False):
        self._authorize(content_id, uid, is_admin)
        self.db.collection(BINDINGS).document(binding_id(content_id, character_id)).delete()
        return {"cleared": True}

    async def delete_assets(self, job_id, uid, *, is_admin=False):
        job = self._job(job_id)
        self._authorize(job["content_id"], uid, is_admin)
        ref = self._ref(job_id)

        @firestore.transactional
        def mark(tx):
            current = ref.get(transaction=tx).to_dict() or {}
            binding = self.db.collection(BINDINGS).document(binding_id(job["content_id"], job["character_id"]))
            active = binding.get(transaction=tx)
            if active.exists and (active.to_dict() or {}).get("job_id") == job_id:
                raise AppError("MODEL3D_IN_USE")
            if (current.get("lease_until") and current["lease_until"] > now()) or current.get("status") in (
                    "pending", "submitting", "generating", "rendering"):
                raise AppError("MODEL3D_IN_PROGRESS")
            tx.update(ref, {"status": "deleting", "updated_at": now()})
        mark(self.db.transaction())
        prefix = f"model3d/{job['uid']}/{job['content_id']}/{job['character_id']}/{job_id}/"
        await asyncio.to_thread(delete_prefix, prefix)
        # tombstone을 보존해 같은 입력의 재요청이 유료 생성을 다시 시작하지 않게 한다.
        ref.update({"status": "deleted", "model_url": None, "model_path": None,
                    "renders": {}, "updated_at": now()})
        return {"job_id": job_id, "deleted": True}

    def _claim(self, job_id, owner):
        ref = self._ref(job_id)

        @firestore.transactional
        def claim(tx):
            snapshot = ref.get(transaction=tx)
            if not snapshot.exists:
                raise AppError("MODEL3D_NOT_FOUND")
            job = snapshot.to_dict()
            if job["status"] in ("ready", "awaiting_client_render", "failed", "render_failed", "stale", "submission_unknown", "deleting", "deleted"):
                return None
            if job.get("lease_until") and job["lease_until"] > now():
                raise Model3DRetry("MODEL3D_IN_PROGRESS")
            job["attempts"] = job.get("attempts", 0) + 1
            tx.update(ref, {"lease_owner": owner, "lease_until": now() + timedelta(seconds=1000),
                            "attempts": job["attempts"], "updated_at": now()})
            return job
        return claim(self.db.transaction())

    def _update(self, job_id, owner, fields):
        ref = self._ref(job_id)

        @firestore.transactional
        def update(tx):
            snapshot = ref.get(transaction=tx)
            if (snapshot.to_dict() or {}).get("lease_owner") != owner:
                raise Model3DRetry("MODEL3D_LEASE_LOST")
            tx.update(ref, {**fields, "updated_at": now()})
        update(self.db.transaction())

    async def process(self, job_id):
        owner = uuid.uuid4().hex
        job = self._claim(job_id, owner)
        if job is None:
            return
        try:
            # media-api의 요청 제한(300초)보다 먼저 중단하고 같은 request_id로 재개한다.
            timeout = 240 if job.get("renderer") == "client" else 800
            await asyncio.wait_for(self._process(job_id, job, owner), timeout=timeout)
        except Model3DRetry:
            if job.get("attempts", 0) < 20:
                raise
            self._update(job_id, owner, {"status": "render_failed" if job.get("model_path") else "failed",
                                         "error_code": "MODEL3D_RETRIES_EXHAUSTED"})
        except AppError as exc:
            self._update(job_id, owner, {"status": "render_failed" if job.get("model_path") else "failed",
                                         "error_code": exc.code})
        except Exception as exc:
            # URL·토큰·프롬프트가 포함될 수 있는 원문 예외를 로그에 남기지 않는다.
            logger.warning("model3d worker retry job=%s error_type=%s", job_id, type(exc).__name__)
            exhausted = job.get("attempts", 0) >= 20
            fields = {"error_code": "MODEL3D_RETRIES_EXHAUSTED" if exhausted else "MODEL3D_WORKER_RETRY"}
            if exhausted:
                fields["status"] = "render_failed" if job.get("model_path") else "failed"
            self._update(job_id, owner, fields)
            if not exhausted:
                raise Model3DRetry("MODEL3D_WORKER_RETRY") from exc
        finally:
            self._update(job_id, owner, {"lease_owner": None, "lease_until": None})

    async def _process(self, job_id, job, owner):
        if not self._current(job):
            self._update(job_id, owner, {"status": "stale", "error_code": "MODEL3D_SOURCE_CHANGED"})
            return
        if not job.get("provider_request_id") and job["status"] == "submitting":
            self._update(job_id, owner, {"status": "submission_unknown",
                                         "error_code": "MODEL3D_SUBMISSION_UNCERTAIN"})
            return
        provider = FalModel3D(job["provider_model"]) if not job.get("model_path") else None
        if not job.get("provider_request_id"):
            png = await asyncio.to_thread(read_source_png, job["source_image_url"])
            self._update(job_id, owner, {"status": "submitting", "source_sha256": hashlib.sha256(png).hexdigest()})
            try:
                submitted = await provider.submit(png, job["resolution"], job["seed"])
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status == 429:
                    self._update(job_id, owner, {"status": "pending", "error_code": "MODEL3D_PROVIDER_BUSY"})
                    raise Model3DRetry("MODEL3D_PROVIDER_BUSY") from exc
                uncertain = status >= 500 or status == 408
                self._update(job_id, owner, {"status": "submission_unknown" if uncertain else "failed",
                    "error_code": "MODEL3D_SUBMISSION_UNCERTAIN" if uncertain else "MODEL3D_PROVIDER_REJECTED"})
                return
            except Exception:
                self._update(job_id, owner, {"status": "submission_unknown",
                                             "error_code": "MODEL3D_SUBMISSION_UNCERTAIN"})
                return
            # 이 write가 실패해도 다음 실행이 submitting을 발견하여 재submit을 멈춘다.
            self._update(job_id, owner, {**submitted, "status": "generating", "error_code": None})
            job.update(submitted)

        prefix = f"model3d/{job['uid']}/{job['content_id']}/{job['character_id']}/{job_id}"
        with TemporaryDirectory(prefix="livay-model3d-") as directory:
            model_file = Path(directory) / "model.glb"
            if job.get("model_path"):
                def read_saved():
                    storage.Client().bucket(get_settings().gcs_bucket_name).blob(job["model_path"]).download_to_filename(
                        str(model_file), timeout=60)
                await asyncio.to_thread(read_saved)
                validate_glb(model_file.read_bytes())
            else:
                deadline = time.monotonic() + get_settings().model3d_poll_seconds
                while True:
                    try:
                        status = await provider.status(job)
                        if status == "COMPLETED":
                            output = await provider.result(job)
                            break
                        if status not in ("IN_QUEUE", "IN_PROGRESS"):
                            raise AppError("MODEL3D_PROVIDER_FAILED")
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code in (400, 401, 403, 404, 422):
                            raise AppError("MODEL3D_PROVIDER_FAILED") from exc
                        raise Model3DRetry("MODEL3D_PROVIDER_UNAVAILABLE") from exc
                    if job.get("renderer") == "client":
                        # 브라우저 재접속 때 같은 request_id의 상태를 한 번씩 확인한다.
                        self._update(job_id, owner, {"attempts": 0, "error_code": None})
                        return
                    if time.monotonic() >= deadline:
                        self._update(job_id, owner, {"error_code": "MODEL3D_PROVIDER_PENDING"})
                        raise Model3DRetry("MODEL3D_PROVIDER_PENDING")
                    await asyncio.sleep(5)
                data = await download_glb(output["model_glb"]["url"])
                if job.get("renderer") == "client" and len(data) > CLIENT_MAX_GLB_BYTES:
                    raise AppError("MODEL3D_FILE_TOO_LARGE")
                stats = validate_glb(data)
                model_file.write_bytes(data)
                model_path = prefix + "/model.glb"
                model_url = await store_asset(data, "model/gltf-binary", model_path)
                job.update(model_path=model_path, model_url=model_url)
                self._update(job_id, owner, {"status": "rendering", "model_path": model_path,
                    "model_url": model_url, "stats": stats, "model_sha256": hashlib.sha256(data).hexdigest()})
            if job.get("renderer") == "client":
                self._update(job_id, owner, {"status": "awaiting_client_render", "error_code": None})
                return
            from app.domains.media.services.model3d_render import render_character_views
            views = await asyncio.to_thread(render_character_views, model_file, Path(directory) / "views")
            renders = {}
            for name, path in views.items():
                renders[name] = await store_asset(path.read_bytes(), "image/png", prefix + f"/{name}.png")
            self._update(job_id, owner, {"status": "ready", "renders": renders, "error_code": None})

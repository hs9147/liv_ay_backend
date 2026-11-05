"""외부 비용 없이 클라이언트 모드와 업로드 신뢰 경계를 검증한다."""
import hashlib
import io
import zipfile
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.media.services import model3d_service as mod
from app.domains.media.services.model3d_client import (
    CLIENT_RENDER_VERSION, RENDER_NAMES, validate_render_bundle,
)
from tests.test_model3d import setup, BODY, SOURCE, glb  # noqa: F401


def bundle(*, size=(512, 768), color="red", names=RENDER_NAMES):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            image = io.BytesIO()
            Image.new("RGBA", size, color).save(image, format="PNG")
            archive.writestr(name + ".png", image.getvalue())
    return output.getvalue()


@pytest.fixture
def client(setup, monkeypatch):
    monkeypatch.setattr(get_settings(), "model3d_renderer", "client")
    monkeypatch.setattr(get_settings(), "model3d_worker_url", None)
    monkeypatch.setattr(get_settings(), "internal_caller_sa_name", None)
    return setup


@pytest.mark.asyncio
async def test_client_needs_no_worker_and_stops_before_blender(client, monkeypatch):
    renderer = AsyncMock(side_effect=AssertionError("must not run blender"))
    monkeypatch.setattr("app.domains.media.services.model3d_render.render_character_views", renderer)
    created = await client.svc.create("admin", BODY, is_admin=True)
    assert created["status"] == "awaiting_client_render"
    assert created["model_sha256"] == hashlib.sha256(glb()).hexdigest()
    assert created["render_version"] == CLIENT_RENDER_VERSION
    client.enqueue.assert_not_awaited()
    renderer.assert_not_called()
    await client.svc.advance(created["job_id"], "author")
    client.provider.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_client_reopen_continues_same_paid_request_and_get_is_readonly(client):
    client.provider.status.return_value = "IN_PROGRESS"
    created = await client.svc.create("admin", BODY, is_admin=True)
    assert created["status"] == "generating"
    client.svc.get(created["job_id"], "author")
    client.provider.status.assert_awaited_once()
    client.provider.status.return_value = "COMPLETED"
    resumed = await client.svc.advance(created["job_id"], "author")
    assert resumed["status"] == "awaiting_client_render"
    client.provider.submit.assert_awaited_once()
    client.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_client_submission_unknown_cannot_charge_again(client):
    import httpx
    client.provider.submit.side_effect = httpx.ReadTimeout("lost response")
    created = await client.svc.create("admin", BODY, is_admin=True)
    await client.svc.advance(created["job_id"], "author")
    assert client.svc.get(created["job_id"], "author")["status"] == "submission_unknown"
    client.provider.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_upload_publishes_all_eight_and_apply_is_explicit(client):
    created = await client.svc.create("admin", BODY, is_admin=True)
    job_id, sha = created["job_id"], created["model_sha256"]
    with pytest.raises(AppError, match="MODEL3D_NOT_READY"):
        client.svc.apply(job_id, "front", "author")
    uploaded = await client.svc.upload_client_renders(job_id, sha, CLIENT_RENDER_VERSION, bundle(), "author")
    assert uploaded["status"] == "ready" and len(uploaded["renders"]) == 8
    assert uploaded["render_origin"] == "client_unverified"
    assert not any(p.startswith(mod.BINDINGS + "/") for p in client.db.data)
    client.svc.apply(job_id, "right", "author")
    binding = client.db.data[mod.BINDINGS + "/" + mod.binding_id("book", "hero")]
    assert binding["render_version"] == CLIENT_RENDER_VERSION
    before = client.uploads.await_count
    await client.svc.upload_client_renders(job_id, sha, CLIENT_RENDER_VERSION, bundle(color="blue"), "author")
    assert client.uploads.await_count == before  # 이미 승인될 수 있는 결과를 교체하지 않는다.


@pytest.mark.asyncio
@pytest.mark.parametrize("case,error", [("owner", "ACCESS_DENIED"), ("hash", "MODEL3D_MODEL_CHANGED"),
    ("profile", "MODEL3D_RENDER_PROFILE_MISMATCH"), ("source", "MODEL3D_SOURCE_CHANGED")])
async def test_reject_upload_before_storage(client, case, error):
    job = await client.svc.create("admin", BODY, is_admin=True)
    sha, profile, uid = job["model_sha256"], CLIENT_RENDER_VERSION, "author"
    if case == "owner":
        uid = "stranger"
    if case == "hash":
        sha = "0" * 64
    if case == "profile":
        profile = "other"
    if case == "source":
        client.db.data["contents_private/book"]["characters"][0]["static"]["base_image_url"] = SOURCE + "new"
    before = client.uploads.await_count
    with pytest.raises(AppError, match=error):
        await client.svc.upload_client_renders(job["job_id"], sha, profile, bundle(), uid)
    assert client.uploads.await_count == before


@pytest.mark.asyncio
async def test_partial_upload_never_publishes_mixed_views_and_retry_is_safe(client):
    job = await client.svc.create("admin", BODY, is_admin=True)
    sha, job_id = job["model_sha256"], job["job_id"]
    uploaded_paths = []

    async def fail_midway(data, mime, path):
        uploaded_paths.append(path)
        if len(uploaded_paths) == 3:
            raise RuntimeError("offline")
        return path
    client.uploads.side_effect = fail_midway
    with pytest.raises(RuntimeError):
        await client.svc.upload_client_renders(job_id, sha, CLIENT_RENDER_VERSION, bundle(), "author")
    result = client.svc.get(job_id, "author")
    assert result["status"] == "awaiting_client_render" and not result.get("renders")
    client.uploads.side_effect = lambda data, mime, path: path
    result = await client.svc.upload_client_renders(job_id, sha, CLIENT_RENDER_VERSION, bundle(color="blue"), "author")
    assert result["status"] == "ready"
    assert uploaded_paths[0].rsplit("/", 1)[0] != result["renders"]["front"].rsplit("/", 1)[0]


@pytest.mark.parametrize("data", [b"not zip", bundle(size=(1, 1)), bundle(color=(0, 0, 0, 0)),
    bundle(names=RENDER_NAMES[:-1]), bundle(names=(*RENDER_NAMES[:-1], "../front")),
    bundle(names=("front",) * 8)])
def test_bundle_rejects_corrupt_empty_dimensions_missing_traversal_and_duplicates(data):
    with pytest.raises(AppError):
        validate_render_bundle(data)


def test_bundle_rejects_zip_bomb_before_decompression():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in RENDER_NAMES:
            archive.writestr(name + ".png", b"a" * (2 * 1024 * 1024 + 1))
    with pytest.raises(AppError, match="MODEL3D_INVALID_RENDER_BUNDLE"):
        validate_render_bundle(output.getvalue())


@pytest.mark.asyncio
async def test_private_model_download_checks_owner_and_content_hash(client, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    job = await client.svc.create("admin", BODY, is_admin=True)
    blob = SimpleNamespace(size=len(glb()), generation=1,
        download_as_bytes=MagicMock(return_value=glb()))
    storage = MagicMock()
    storage.bucket.return_value.get_blob.return_value = blob
    monkeypatch.setattr(mod.storage, "Client", lambda: storage)
    with pytest.raises(AppError, match="ACCESS_DENIED"):
        await client.svc.read_client_model(job["job_id"], "stranger")
    storage.bucket.assert_not_called()
    assert await client.svc.read_client_model(job["job_id"], "author") == glb()
    blob.download_as_bytes.assert_called_with(if_generation_match=1, timeout=60)
    blob.download_as_bytes.return_value = b"changed"
    with pytest.raises(AppError, match="MODEL3D_MODEL_CHANGED"):
        await client.svc.read_client_model(job["job_id"], "author")


@pytest.mark.asyncio
async def test_pending_paid_submission_stays_admin_only(client):
    client.provider.submit.side_effect = None
    job = await client.svc.create("admin", BODY, is_admin=True)
    client.svc._ref(job["job_id"]).update({"status": "pending", "provider_request_id": None})
    with pytest.raises(AppError, match="ACCESS_DENIED"):
        await client.svc.advance(job["job_id"], "author")


@pytest.mark.asyncio
async def test_source_change_during_upload_never_publishes(client):
    job = await client.svc.create("admin", BODY, is_admin=True)
    def change_source(data, mime, path):
        client.db.data["contents_private/book"]["characters"][0]["static"]["base_image_url"] = SOURCE + "new"
        return path
    client.uploads.side_effect = change_source
    with pytest.raises(AppError, match="MODEL3D_SOURCE_CHANGED"):
        await client.svc.upload_client_renders(job["job_id"], job["model_sha256"], CLIENT_RENDER_VERSION, bundle(), "author")
    assert client.svc.get(job["job_id"], "author")["status"] == "awaiting_client_render"


@pytest.mark.asyncio
async def test_http_exchange_validates_auth_mime_hash_size_and_explicit_approval(client, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.core.dependencies import AuthenticatedUser, get_current_user
    from app.domains.media.routes import model3d as route
    job = await client.svc.create("admin", BODY, is_admin=True)
    monkeypatch.setattr(route, "service", lambda: client.svc)
    app = FastAPI()
    app.include_router(route.router, prefix="/api/v1")
    http = TestClient(app)
    path = f"/api/v1/model3d/jobs/{job['job_id']}/renders"
    params = {"model_sha256": job["model_sha256"], "profile": CLIENT_RENDER_VERSION}
    assert http.put(path, params=params, content=b"zip").status_code == 422  # missing Authorization
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser("stranger", None)
    assert http.put(path, params=params, content=b"zip").status_code == 403
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser("author", None)
    assert http.put(path, params=params, content=b"zip").status_code == 422
    with monkeypatch.context() as patch:
        patch.setattr(route, "MAX_BUNDLE_BYTES", 10)
        response = http.put(path, params=params, content=b"a" * 11, headers={"Content-Type": "application/zip"})
        assert response.status_code == 413
    # 실제 브라우저 아티팩트를 주입하면 같은 HTTP/서비스/검증 경로를 그대로 통과시킨다.
    import os
    from pathlib import Path
    browser_zip = os.environ.get("MODEL3D_BROWSER_BUNDLE")
    data = Path(browser_zip).read_bytes() if browser_zip else bundle()
    response = http.put(path, params=params, content=data, headers={"Content-Type": "application/zip"})
    assert response.status_code == 200 and len(response.json()["renders"]) == 8
    assert http.post(f"/api/v1/model3d/jobs/{job['job_id']}/apply", json={"front_view": "front"}).status_code == 200


def test_studio_can_preflight_media_render_requests_but_unknown_origin_cannot():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from fastapi.middleware.cors import CORSMiddleware
    from app.entrypoints.media_api import app
    configured = next(m for m in app.user_middleware if m.cls is CORSMiddleware)
    options = dict(configured.kwargs)
    assert get_settings().studio_origins_list[0] in options["allow_origins"]
    # 개발 기본값 '*'만 제외한다. 운영 YAML은 허용 출처를 명시한다.
    options["allow_origins"] = [o for o in options["allow_origins"] if o != "*"]
    isolated = FastAPI()
    isolated.add_middleware(CORSMiddleware, **options)
    http = TestClient(isolated)
    headers = {"Origin": get_settings().studio_origins_list[0], "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": "authorization,content-type,x-request-id"}
    path = "/api/v1/model3d/jobs/" + "a" * 64 + "/renders"
    assert http.options(path, headers=headers).status_code == 200
    headers["Origin"] = "https://not-ours.example"
    assert http.options(path, headers=headers).status_code == 400

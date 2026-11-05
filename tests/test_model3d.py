"""외부 비용 없이 작업 재전송·불확실한 submit·승인·원본 교체를 검증한다."""
import copy
import json
import struct
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from google.api_core.exceptions import AlreadyExists
from PIL import Image

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.media.services import model3d_io as io_mod
from app.domains.media.services import model3d_service as mod
from app.domains.media.services.model3d_references import character_references
from app.models.model3d import CharacterModel3DRequest


class Snapshot:
    def __init__(self, ref):
        self.id, self.reference = ref.id, ref
        self.data = copy.deepcopy(ref.db.data.get(ref.path))
        self.exists = self.data is not None

    def to_dict(self):
        return copy.deepcopy(self.data)


class Ref:
    def __init__(self, db, path):
        self.db, self.path = db, path
        self.id = path.split("/")[-1]

    def get(self, transaction=None):
        return Snapshot(self)

    def create(self, data):
        if self.path in self.db.data:
            raise AlreadyExists("exists")
        self.set(data)

    def set(self, data):
        self.db.data[self.path] = copy.deepcopy(data)

    def update(self, data):
        self.db.data[self.path].update(copy.deepcopy(data))

    def delete(self):
        self.db.data.pop(self.path, None)


class DB:
    def __init__(self):
        self.data = {}

    def collection(self, name):
        return SimpleNamespace(document=lambda key: Ref(self, name + "/" + key))

    def transaction(self):
        return SimpleNamespace(set=lambda ref, data: ref.set(data), update=lambda ref, data: ref.update(data))

    def get_all(self, refs):
        # Firestore get_all의 반환 순서에 의존하지 않아야 한다.
        return [ref.get() for ref in reversed(refs)]


def glb(document=None):
    document = document or {"asset": {"version": "2.0"}, "meshes": [{"primitives": []}]}
    data = json.dumps(document).encode()
    data += b" " * (-len(data) % 4)
    chunks = struct.pack("<II", len(data), 0x4E4F534A) + data + struct.pack("<II", 4, 0x004E4942) + b"\0" * 4
    return struct.pack("<4sII", b"glTF", 2, len(chunks) + 12) + chunks


SOURCE = "https://firebasestorage.googleapis.com/v0/b/test-bucket/o/image%2Fchar%2Fhero.webp?alt=media&token=private"
BODY = CharacterModel3DRequest(content_id="book", character_id="hero")


@pytest.fixture
def setup(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "model3d_enabled", True)
    monkeypatch.setattr(settings, "model3d_renderer", "blender")
    monkeypatch.setattr(settings, "model3d_references_enabled", True)
    monkeypatch.setattr(settings, "model3d_worker_url", "https://renderer-test.run.app")
    monkeypatch.setattr(settings, "internal_caller_sa_name", "backend")
    monkeypatch.setattr(settings, "fal_api_key", "not-a-real-key")
    monkeypatch.setattr(mod.firestore, "transactional", lambda fn: fn)
    db = DB()
    db.collection("contents_public").document("book").set({"author_uid": "author"})
    db.collection("contents_private").document("book").set({"characters": [
        {"character_id": "hero", "static": {"base_image_url": SOURCE}}]})
    enqueue = AsyncMock()
    monkeypatch.setattr(mod, "enqueue_model3d", enqueue)
    provider = SimpleNamespace(
        submit=AsyncMock(return_value={"provider_request_id": "fal-request-1",
            "provider_status_url": "https://queue.fal.run/fal-ai/trellis-2/requests/fal-request-1/status",
            "provider_response_url": "https://queue.fal.run/fal-ai/trellis-2/requests/fal-request-1"}),
        status=AsyncMock(return_value="COMPLETED"),
        result=AsyncMock(return_value={"model_glb": {"url": "https://v3.fal.media/model.glb"}}),
    )
    monkeypatch.setattr(mod, "FalModel3D", lambda model: provider)
    monkeypatch.setattr(mod, "read_source_png", lambda url: b"png-source")
    monkeypatch.setattr(mod, "download_glb", AsyncMock(return_value=glb()))
    uploads = AsyncMock(side_effect=lambda data, mime, path: "https://storage.example/" + path)
    monkeypatch.setattr(mod, "store_asset", uploads)

    def render(model_file, output_dir):
        output_dir.mkdir()
        paths = {}
        for view in mod.VIEWS:
            for name in (view, view + "_closeup"):
                path = output_dir / f"{name}.png"
                Image.new("RGBA", (512, 768), "red").save(path)
                paths[name] = path
        return paths
    monkeypatch.setattr("app.domains.media.services.model3d_render.render_character_views", render)
    return SimpleNamespace(db=db, svc=mod.CharacterModel3DService(db), enqueue=enqueue,
                           provider=provider, uploads=uploads)


@pytest.mark.asyncio
async def test_duplicate_creation_and_worker_redelivery_do_not_regenerate(setup):
    first = await setup.svc.create("admin", BODY, is_admin=True)
    second = await setup.svc.create("admin", BODY, is_admin=True)
    assert first["job_id"] == second["job_id"]
    setup.enqueue.assert_awaited_once()
    await setup.svc.process(first["job_id"])
    await setup.svc.process(first["job_id"])
    result = setup.svc.get(first["job_id"], "author")
    assert result["status"] == "ready"
    assert len(result["renders"]) == 8
    assert result["source_current"]
    setup.provider.submit.assert_awaited_once()
    assert setup.uploads.await_args_list[0].args[1] == "model/gltf-binary"


@pytest.mark.asyncio
async def test_creation_is_admin_only_and_disabled_by_config(setup, monkeypatch):
    with pytest.raises(AppError, match="ACCESS_DENIED"):
        await setup.svc.create("author", BODY)
    monkeypatch.setattr(get_settings(), "model3d_enabled", False)
    with pytest.raises(AppError, match="MODEL3D_DISABLED"):
        await setup.svc.create("admin", BODY, is_admin=True)
    setup.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_timeout_is_not_automatically_retried(setup):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    setup.provider.submit.side_effect = httpx.ReadTimeout("lost submit response")
    await setup.svc.process(created["job_id"])
    await setup.svc.process(created["job_id"])
    assert setup.svc.get(created["job_id"], "author")["status"] == "submission_unknown"
    with pytest.raises(AppError, match="MODEL3D_SUBMISSION_UNCERTAIN"):
        await setup.svc.resume(created["job_id"], "admin", is_admin=True)
    setup.provider.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_submission_recovers_existing_request_without_submit(setup):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    setup.svc._ref(created["job_id"]).update({"status": "submission_unknown"})
    await setup.svc.recover(created["job_id"], "existing-fal-id", "admin", is_admin=True)
    await setup.svc.process(created["job_id"])
    assert setup.svc.get(created["job_id"], "author")["status"] == "ready"
    setup.provider.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_crash_during_submit_does_not_make_another_paid_request(setup):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    setup.svc._ref(created["job_id"]).update({"status": "submitting"})
    await setup.svc.process(created["job_id"])
    assert setup.svc.get(created["job_id"], "author")["status"] == "submission_unknown"
    setup.provider.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_poll_timeout_resumes_same_request(setup, monkeypatch):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    setup.provider.status.return_value = "IN_PROGRESS"
    clock = iter([0, 1000])
    with monkeypatch.context() as patch:
        patch.setattr(mod, "time", SimpleNamespace(monotonic=lambda: next(clock)))
        with pytest.raises(mod.Model3DRetry, match="MODEL3D_PROVIDER_PENDING"):
            await setup.svc.process(created["job_id"])
    setup.provider.status.return_value = "COMPLETED"
    await setup.svc.process(created["job_id"])
    setup.provider.submit.assert_awaited_once()
    assert setup.svc.get(created["job_id"], "author")["status"] == "ready"


@pytest.mark.asyncio
async def test_changed_source_stops_before_paid_submit(setup):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    setup.db.data["contents_private/book"]["characters"][0]["static"]["base_image_url"] = SOURCE + "new"
    await setup.svc.process(created["job_id"])
    assert setup.svc.get(created["job_id"], "author")["status"] == "stale"
    setup.provider.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_lease_prevents_concurrent_processing(setup):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    setup.svc._ref(created["job_id"]).update({"lease_owner": "other", "lease_until": mod.now() + timedelta(seconds=30)})
    with pytest.raises(mod.Model3DRetry, match="MODEL3D_IN_PROGRESS"):
        await setup.svc.process(created["job_id"])
    setup.provider.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_author_can_apply_and_source_change_invalidates_binding(setup):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    job_id = created["job_id"]
    with pytest.raises(AppError, match="MODEL3D_NOT_READY"):
        setup.svc.apply(job_id, "front", "author")
    await setup.svc.process(job_id)
    with pytest.raises(AppError, match="ACCESS_DENIED"):
        setup.svc.apply(job_id, "front", "stranger")
    setup.svc.apply(job_id, "right", "author")
    chars = [{"character_id": "hero", "base_image_url": SOURCE, "closeup_image_url": "old-closeup", "position": "front_left"}]
    urls, ids = await character_references(setup.db, "book", chars)
    assert urls == [setup.svc.get(job_id, "author")["renders"]["right_closeup"]]
    assert ids == [job_id]
    chars[0]["base_image_url"] = SOURCE + "changed"
    urls, ids = await character_references(setup.db, "book", chars)
    assert urls == ["old-closeup"] and ids == []
    with pytest.raises(AppError, match="MODEL3D_REFERENCE_REQUIRED"):
        await character_references(setup.db, "book", chars, "model3d")
    setup.db.data["contents_private/book"]["characters"][0]["static"]["base_image_url"] = SOURCE + "changed"
    with pytest.raises(AppError, match="MODEL3D_SOURCE_CHANGED"):
        setup.svc.apply(job_id, "front", "author")


@pytest.mark.asyncio
async def test_explicit_image_mode_ignores_binding_and_disabled_auto_keeps_compatibility(setup, monkeypatch):
    chars = [{"character_id": "hero", "base_image_url": SOURCE, "position": "rear"}]
    assert await character_references(setup.db, "book", chars, "image") == ([SOURCE], [])
    monkeypatch.setattr(get_settings(), "model3d_references_enabled", False)
    assert await character_references(setup.db, "book", chars) == ([SOURCE], [])
    with pytest.raises(AppError, match="MODEL3D_DISABLED"):
        await character_references(setup.db, "book", chars, "model3d")


@pytest.mark.asyncio
async def test_delete_requires_unbind_and_tombstone_prevents_regeneration(setup, monkeypatch):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    job_id = created["job_id"]
    await setup.svc.process(job_id)
    setup.svc.apply(job_id, "front", "author")
    deleted = MagicMock(return_value=9)
    monkeypatch.setattr(mod, "delete_prefix", deleted)
    with pytest.raises(AppError, match="MODEL3D_IN_USE"):
        await setup.svc.delete_assets(job_id, "author")
    setup.svc.clear_binding("book", "hero", "author")
    await setup.svc.delete_assets(job_id, "author")
    assert deleted.call_args.args[0].endswith(job_id + "/")
    again = await setup.svc.create("admin", BODY, is_admin=True)
    assert again["status"] == "deleted"
    setup.provider.submit.assert_awaited_once()
    with pytest.raises(AppError, match="MODEL3D_CANNOT_RESUME"):
        await setup.svc.resume(job_id, "admin", is_admin=True)


@pytest.mark.asyncio
async def test_admin_can_clean_orphaned_assets_after_content_deleted(setup, monkeypatch):
    created = await setup.svc.create("admin", BODY, is_admin=True)
    job_id = created["job_id"]
    await setup.svc.process(job_id)
    setup.svc.apply(job_id, "front", "author")
    setup.db.data.pop("contents_public/book")
    setup.svc.clear_binding("book", "hero", "admin", is_admin=True)
    monkeypatch.setattr(mod, "delete_prefix", lambda prefix: 9)
    assert (await setup.svc.delete_assets(job_id, "admin", is_admin=True))["deleted"]


@pytest.mark.asyncio
async def test_queue_failure_keeps_the_same_job_for_safe_reenqueue(setup):
    setup.enqueue.side_effect = RuntimeError("queue unavailable")
    with pytest.raises(AppError, match="MODEL3D_QUEUE_UNAVAILABLE"):
        await setup.svc.create("admin", BODY, is_admin=True)
    assert len([path for path in setup.db.data if path.startswith(mod.JOBS + "/")]) == 1
    setup.enqueue.side_effect = None
    created = await setup.svc.create("admin", BODY, is_admin=True)
    assert created["status"] == "pending"
    setup.provider.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_stored_asset_retry_keeps_existing_download_token(monkeypatch):
    blob = SimpleNamespace(metadata={"firebaseStorageDownloadTokens": "original-token"})
    bucket = MagicMock()
    bucket.name = "test-bucket"
    bucket.get_blob.return_value = blob
    client = MagicMock()
    client.bucket.return_value = bucket
    monkeypatch.setattr(io_mod.storage, "Client", lambda: client)
    url = await io_mod.store_asset(b"glb", "model/gltf-binary", "model3d/job/model.glb")
    assert url.endswith("token=original-token")
    bucket.blob.assert_not_called()


@pytest.mark.asyncio
async def test_cloud_tasks_payload_is_durable_authenticated_and_contains_only_job_id(setup, monkeypatch):
    from app.core.internal_auth import INTERNAL_AUDIENCE
    session = MagicMock()
    session.post.return_value.status_code = 200
    monkeypatch.setattr(io_mod.google.auth, "default", lambda **kw: ("adc", "test-project"))
    manager = MagicMock()
    manager.__enter__.return_value = session
    monkeypatch.setattr(io_mod, "AuthorizedSession", lambda credentials: manager)
    await io_mod.enqueue_model3d("a" * 64)
    payload = session.post.call_args.kwargs["json"]["task"]
    assert payload["dispatchDeadline"] == "900s"
    assert payload["httpRequest"]["oidcToken"]["audience"] == INTERNAL_AUDIENCE
    assert payload["httpRequest"]["url"].endswith("/internal/model3d/" + "a" * 64)
    assert "body" not in payload["httpRequest"]


@pytest.mark.parametrize("url", ["http://127.0.0.1/model", "https://example.com/a.glb", "https://fal.media.evil.test/a.glb"])
@pytest.mark.asyncio
async def test_glb_download_rejects_untrusted_hosts_before_network(url):
    with pytest.raises(AppError, match="MODEL3D_INVALID_DOWNLOAD_URL"):
        await io_mod.download_glb(url)


def test_glb_rejects_external_resources_and_invalid_header():
    assert io_mod.validate_glb(glb())["meshes"] == 1
    with pytest.raises(AppError, match="MODEL3D_INVALID_GLB"):
        io_mod.validate_glb(b"glTF-not-a-model")
    with pytest.raises(AppError, match="MODEL3D_EXTERNAL_RESOURCE"):
        io_mod.validate_glb(glb({"asset": {"version": "2.0"}, "meshes": [{}],
                               "images": [{"uri": "file:///private/secret.png"}]}))
    with pytest.raises(AppError, match="MODEL3D_INVALID_GLB"):
        io_mod.validate_glb(glb()[:-1])


def test_source_requires_own_storage_bucket():
    assert io_mod.source_object_path(SOURCE, "test-bucket") == "image/char/hero.webp"
    with pytest.raises(AppError, match="MODEL3D_SOURCE_NOT_STORED"):
        io_mod.source_object_path(SOURCE, "different-bucket")


@pytest.mark.asyncio
async def test_fal_contract_uses_queue_and_persists_returned_urls(monkeypatch):
    monkeypatch.setattr(get_settings(), "fal_api_key", "fake")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"request_id": "r1",
            "status_url": "https://queue.fal.run/fal-ai/trellis-2/requests/r1/status",
            "response_url": "https://queue.fal.run/fal-ai/trellis-2/requests/r1/response"})
    original = httpx.AsyncClient
    monkeypatch.setattr(io_mod.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    result = await io_mod.FalModel3D("fal-ai/trellis-2").submit(b"png", 1024, 7)
    assert result["provider_request_id"] == "r1"
    assert result["provider_response_url"].endswith("/response")
    payload = json.loads(requests[0].content)
    assert payload["image_url"].startswith("data:image/png;base64,")
    assert payload["seed"] == 7 and payload["decimation_target"] == 50000

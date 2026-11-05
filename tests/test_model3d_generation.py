"""승인된 3D 렌더가 실제 이미지·비디오 진입점까지 전달되는지 검사한다."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.core.errors import AppError
from app.domains.media.services import image_gen_service as images
from app.domains.media.services import video_gen_service as videos
from app.models.image import ImageStyle


def image_service():
    service = images.ImageGenService.__new__(images.ImageGenService)
    service.db = MagicMock()
    service.monitor = MagicMock()
    service.credit = MagicMock()
    service.credit.apply_gem.return_value = {"balance_after": 100}
    service.prompt_gen = SimpleNamespace(scene_prompt=AsyncMock(return_value=("scene", "negative")))
    service._get_is_adult = MagicMock(return_value=False)
    service._get_era = MagicMock(return_value="modern")
    service._get_scene_chars_info = MagicMock(return_value=[{"character_id": "hero", "base_image_url": "original"}])
    service._resolve_provider = MagicMock(return_value="fal")
    service._assert_prompt_moderation = AsyncMock()
    service._call_provider = AsyncMock(return_value="provider-image")
    service._load_from_url = AsyncMock(return_value=b"image")
    service._save_to_storage = AsyncMock(return_value="saved-image")
    service._save_media_metadata = AsyncMock(return_value="media-id")
    return service


@pytest.mark.asyncio
async def test_scene_image_consumes_3d_renders_and_records_provenance(monkeypatch):
    service = image_service()
    monkeypatch.setattr(images, "fetch_session_scene", lambda *a: ({"scene_id": "s"}, "book", {}, {}))
    refs = AsyncMock(return_value=(["3d-render.png"], ["model-id"]))
    monkeypatch.setattr("app.domains.media.services.model3d_references.character_references", refs)
    await service._generate_image("user", "session", "scene", ImageStyle.ANIME, reference_mode="model3d")
    assert service._call_provider.await_args.kwargs["ref_urls"] == ["3d-render.png"]
    assert service._save_media_metadata.await_args.kwargs["reference_model_ids"] == ["model-id"]
    assert refs.await_args.args[-1] == "model3d"


@pytest.mark.asyncio
async def test_missing_required_model_is_rejected_before_gem_charge(monkeypatch):
    service = image_service()
    monkeypatch.setattr(images, "fetch_session_scene", lambda *a: ({"scene_id": "s"}, "book", {}, {}))
    monkeypatch.setattr("app.domains.media.services.model3d_references.character_references",
                        AsyncMock(side_effect=AppError("MODEL3D_REFERENCE_REQUIRED")))
    with pytest.raises(AppError, match="MODEL3D_REFERENCE_REQUIRED"):
        await service._generate_image("user", "session", "scene", ImageStyle.ANIME, reference_mode="model3d")
    service.credit.apply_gem.assert_not_called()
    service._call_provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_vertex_route_cannot_silently_drop_approved_3d_references(monkeypatch):
    service = image_service()
    service._resolve_provider.return_value = "vertex"
    monkeypatch.setattr(images, "fetch_session_scene", lambda *a: ({"scene_id": "s"}, "book", {}, {}))
    monkeypatch.setattr("app.domains.media.services.model3d_references.character_references",
                        AsyncMock(return_value=(["3d-render.png"], ["model-id"])))
    with pytest.raises(AppError, match="MODEL3D_REFERENCE_PROVIDER_UNSUPPORTED"):
        await service._generate_image("user", "session", "scene", ImageStyle.ANIME)
    service.credit.apply_gem.assert_not_called()


@pytest.mark.asyncio
async def test_video_uses_3d_refs_for_keyframe_and_keeps_img2vid_pipeline(monkeypatch):
    img = image_service()
    monkeypatch.setattr(images, "ImageGenService", lambda db: img)
    service = videos.VideoGenService.__new__(videos.VideoGenService)
    service.db, service.credit, service.monitor = MagicMock(), MagicMock(), MagicMock()
    service.credit.apply_gem.return_value = {"balance_after": 100}
    service.prompt_gen = SimpleNamespace(scene_video_prompt=AsyncMock(return_value=("image prompt", "motion prompt")))
    service._upload_to_storage = AsyncMock()
    service._get_is_adult = MagicMock(return_value=False)
    service._generate_keyframe = AsyncMock(return_value=("keyframe.png", "gs://bucket/keyframe.png"))
    service._call_provider_img2vid = AsyncMock(return_value="generated.mp4")
    service._merge_tts_audio = AsyncMock(return_value="final.mp4")
    service._save_media_metadata = AsyncMock(return_value="media-id")
    monkeypatch.setattr(videos, "fetch_session_scene", lambda *a: ({"scene_id": "s"}, "book", {}, {}))
    monkeypatch.setattr("app.domains.media.services.model3d_references.character_references",
                        AsyncMock(return_value=(["3d-render.png"], ["model-id"])))
    result = await service.generate("user", "session", "scene", ImageStyle.ANIME, reference_mode="model3d")
    assert service._generate_keyframe.await_args.args[-1] == ["3d-render.png"]
    assert service._call_provider_img2vid.await_args.args == ("motion prompt", "keyframe.png")
    assert service._save_media_metadata.await_args.kwargs["reference_model_ids"] == ["model-id"]
    assert result["video_url"] == "final.mp4"


def test_routes_require_admin_for_paid_creation_and_owner_for_apply(monkeypatch):
    from app.entrypoints.media_api import app
    from app.domains.media.routes import model3d
    fake = SimpleNamespace(create=AsyncMock(return_value={"job_id": "job", "status": "pending"}),
                           apply=MagicMock(side_effect=AppError("ACCESS_DENIED")))
    monkeypatch.setattr(model3d, "service", lambda: fake)
    client = TestClient(app)
    try:
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser("author", None)
        result = client.post("/api/v1/model3d/characters", json={"content_id": "book", "character_id": "hero"})
        assert result.status_code == 403
        fake.create.assert_not_awaited()
        app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser("admin", None, is_admin=True)
        result = client.post("/api/v1/model3d/characters", json={"content_id": "book", "character_id": "hero"})
        assert result.status_code == 202
        result = client.post("/api/v1/model3d/jobs/job/apply", json={"front_view": "right"})
        assert result.status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_worker_has_no_public_generation_route():
    from app.entrypoints.model3d_worker import app
    assert set(app.openapi()["paths"]) == {"/health", "/internal/model3d/{job_id}"}
    assert TestClient(app).post("/internal/model3d/" + "a" * 64).status_code == 422

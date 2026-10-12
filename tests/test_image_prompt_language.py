"""이미지 생성 프롬프트 언어(키워드/자연어) 분류 + data URI 로딩 단위 테스트.

SD(Stable Diffusion) 계열 모델만 키워드 프롬프트, 그 외(FLUX/Imagen/GPT-Image)는
자연어 프롬프트를 쓴다. 로컬 디스크 저장 없이 base64 data URI로 이미지 바이트를
주고받는지도 함께 검증한다(Cloud Run 환경 대응).
"""
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.image import ImageProvider, ImageStyle, ImageTarget
from app.domains.media.services.image_gen_service import ImageGenService, _classify_model_family, _fal_payload, settings


def _service() -> ImageGenService:
    return ImageGenService(db=MagicMock())


def test_classify_model_family():
    assert _classify_model_family("aisha-ai-official/animagine-xl-v4-opt:abc") == "animagine"
    assert _classify_model_family("black-forest-labs/flux-dev") == "flux"
    assert _classify_model_family("google/imagen-4-fast") == "imagen"
    assert _classify_model_family("openai/gpt-image-1") == "gpt_image"
    assert _classify_model_family("some/sdxl-checkpoint") == "sdxl"
    assert _classify_model_family("") == "sdxl"


@pytest.mark.parametrize(
    "provider,model_id,expected_natural_language",
    [
        (ImageProvider.VERTEX.value, "", True),
        (ImageProvider.SDWEBUI.value, "", False),
        (ImageProvider.REPLICATE.value, "aisha-ai-official/animagine-xl-v4-opt", False),
        (ImageProvider.REPLICATE.value, "some/sdxl-checkpoint", False),
        (ImageProvider.REPLICATE.value, "black-forest-labs/flux-dev", True),
        (ImageProvider.REPLICATE.value, "google/imagen-4-fast", True),
        (ImageProvider.REPLICATE.value, "openai/gpt-image-1", True),
        (ImageProvider.FAL.value, "fal-ai/flux/dev", True),
        (ImageProvider.FAL.value, "fal-ai/some-sdxl-model", False),
    ],
)
def test_uses_natural_language_prompt(provider, model_id, expected_natural_language):
    svc = _service()
    assert svc._uses_natural_language_prompt(provider, model_id) is expected_natural_language


def test_fal_payload_gpt_image_uses_quality_medium_no_diffusion_params():
    payload = _fal_payload("openai/gpt-image-2", "a cat", 832, 1216, is_adult=False)
    assert payload == {
        "prompt": "a cat",
        "image_size": {"width": 832, "height": 1216},
        "quality": "medium",
    }
    assert "num_inference_steps" not in payload
    assert "enable_safety_checker" not in payload


def test_fal_payload_flux_keeps_diffusion_params():
    payload = _fal_payload("fal-ai/flux/dev", "a cat", 832, 1216, is_adult=True)
    assert payload == {
        "prompt": "a cat",
        "image_size": {"width": 832, "height": 1216},
        "num_inference_steps": 28,
        "enable_safety_checker": False,
    }


def test_fal_payload_low_quality():
    """배경 풀 저화질 생성: gpt-image는 quality=low, diffusion은 스텝 축소."""
    gpt = _fal_payload("openai/gpt-image-2", "a cat", 832, 1216, is_adult=False, quality="low")
    assert gpt["quality"] == "low"
    flux = _fal_payload("fal-ai/flux/dev", "a cat", 832, 1216, is_adult=False, quality="low")
    assert flux["num_inference_steps"] == 18


def test_fal_background_payload_preserves_negative_prompt():
    payload = _fal_payload(
        "fal-ai/flux-general", "a medieval shop", 832, 1216,
        is_adult=False, quality="low", negative_prompt="people, text, traffic signs",
    )
    assert payload["num_inference_steps"] == 28
    assert payload["negative_prompt"] == "people, text, traffic signs"
    assert "negative_prompt" not in _fal_payload(
        "fal-ai/flux/dev", "a medieval shop", 832, 1216,
        is_adult=False, negative_prompt="people",
    )


@pytest.mark.asyncio
async def test_curated_pool_background_uses_description_without_scene_rewrite():
    svc = _service()
    svc.bg_pool = MagicMock()
    svc.bg_pool.get_image_url.return_value = None
    svc.bg_pool.mark_generating.return_value = True
    svc.prompt_gen.scene_prompt = AsyncMock()
    svc._get_is_adult = MagicMock(return_value=False)
    svc._call_provider = AsyncMock(return_value="https://example.com/generated.png")
    svc._load_from_url = AsyncMock(return_value=b"webp")
    svc._save_to_storage = AsyncMock(return_value="https://example.com/pool.webp")

    result = await svc.generate_pool_background(
        content_id="cnt_test", era="판타지", location="루멘 잡화점 앞",
        world_state={}, style=ImageStyle.ANIME,
        scene_data={"background_description": "A timber-and-stone supply shop fills the frame."},
    )

    assert result == "https://example.com/pool.webp"
    svc.prompt_gen.scene_prompt.assert_not_awaited()
    args, kwargs = svc._call_provider.await_args
    assert "A timber-and-stone supply shop fills the frame." in args[0]
    assert "루멘 잡화점 앞" in args[0]
    assert "traffic signs" in args[1]
    assert args[2] == ImageTarget.BACKGROUND
    assert kwargs["quality"] == "low"


@pytest.mark.asyncio
async def test_vertex_background_uses_gemini_image_response():
    svc = _service()
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=SimpleNamespace(candidates=[
        SimpleNamespace(content=SimpleNamespace(parts=[
            SimpleNamespace(text="Here is an image", inline_data=None),
            SimpleNamespace(text=None, inline_data=SimpleNamespace(data=b"image-bytes", mime_type="image/png")),
        ])),
    ]))
    with patch.object(settings, "vertex_image_model_background", "gemini-2.5-flash-image"), \
         patch("app.shared.vertex_ai_service._ensure_genai_init", return_value=client) as init:
        result = await svc._call_vertex_imagen("empty fantasy shop", 832, 1216, ImageTarget.BACKGROUND)

    init.assert_called_once_with("global")
    assert result == f"data:image/png;base64,{base64.b64encode(b'image-bytes').decode()}"
    call = client.aio.models.generate_content.await_args
    assert call.kwargs["model"] == "gemini-2.5-flash-image"
    assert call.kwargs["config"].image_config.aspect_ratio == "9:16"


@pytest.mark.asyncio
async def test_vertex_background_keeps_exclusion_instructions():
    svc = _service()
    svc._resolve_provider = MagicMock(return_value="vertex")
    svc._call_vertex_imagen = AsyncMock(return_value="data:image/png;base64,YQ==")

    await svc._call_provider(
        "fantasy shop", "people, signs", ImageTarget.BACKGROUND, ImageStyle.ANIME,
    )

    prompt = svc._call_vertex_imagen.await_args.args[0]
    assert prompt.startswith("fantasy shop")
    assert "Avoid these visual elements: people, signs." in prompt


@pytest.mark.asyncio
async def test_load_from_url_decodes_data_uri_without_disk():
    svc = _service()
    raw = b"not really a png but bytes are bytes"
    data_uri = f"data:image/png;base64,{base64.b64encode(raw).decode()}"

    # PIL이 디코딩 못 해도(가짜 바이트) WebP 변환 실패 시 원본 바이트로 폴백하므로 값 검증 가능
    result = await svc._load_from_url(data_uri)
    assert result == raw

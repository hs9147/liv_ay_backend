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


@pytest.mark.parametrize("is_adult", [False, True])
@pytest.mark.parametrize("refs", [["https://x/a.png"], ["https://x/a.png", "https://x/b.png"]])
def test_fal_img2img_safety_follows_nsfw_flag(monkeypatch, is_adult, refs):
    """참조 이미지 생성도 텍스트→이미지와 같이 NSFW 플래그를 따른다(전엔 늘 꺼져 있었다)."""
    import asyncio
    from app.domains.media.services import image_gen_service as mod

    sent = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"images": [{"url": "https://out/img.png"}]}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            sent.update(json)
            return _Resp()

    monkeypatch.setattr(mod.settings, "fal_api_key", "test-key", raising=False)
    monkeypatch.setattr(mod.httpx, "AsyncClient", _Client)
    url = asyncio.run(_service()._call_fal_img2img("a cat", 832, 1216, refs, is_adult=is_adult))
    assert url == "https://out/img.png"
    if len(refs) > 1:
        assert sent["safety_tolerance"] == (6 if is_adult else 2)
    else:
        assert sent["enable_safety_checker"] is (not is_adult)

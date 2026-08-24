"""산출물 파일에 붙는 생성형 AI 표시 (권고안 2번).

**바이트를 실제로 만들어 확인한다.** "표시하는 함수를 부른다"까지만 보면, 인코더가
그 인자를 조용히 버려도 검사는 통과한다 — 그 경우 파일은 표식 없이 나가고 아무도
모른다. Pillow의 WebP XMP 지원은 버전에 따라 다르므로 더욱 그렇다.
"""
import io

import pytest
from PIL import Image

from app.shared.ai_watermark import (
    TRAINED_ALGORITHMIC_MEDIA,
    XMP_PACKET,
    ffmpeg_metadata_args,
)


def test_the_standard_value_is_the_iptc_one():
    """자체 문자열을 지어내면 어느 도구도 읽지 못한다."""
    assert TRAINED_ALGORITHMIC_MEDIA.endswith("/trainedAlgorithmicMedia")
    assert "iptc.org" in TRAINED_ALGORITHMIC_MEDIA


def test_generated_images_actually_carry_the_marker_in_their_bytes():
    from app.domains.media.services.image_gen_service import ImageGenService

    source = io.BytesIO()
    Image.new("RGB", (16, 16), (10, 20, 30)).save(source, format="PNG")

    webp = ImageGenService._convert_to_webp(None, source.getvalue())

    # 바이트 안에 표준값이 실제로 들어 있는가.
    assert TRAINED_ALGORITHMIC_MEDIA.encode() in webp
    # 그리고 표준 경로로 읽히는가 — 문자열이 우연히 섞인 것과 다르다.
    assert Image.open(io.BytesIO(webp)).info.get("xmp") == XMP_PACKET


def test_the_marked_image_is_still_a_valid_image():
    # 표시하느라 그림이 깨지면 그건 표시가 아니라 파손이다.
    from app.domains.media.services.image_gen_service import ImageGenService

    source = io.BytesIO()
    Image.new("RGB", (24, 8), (200, 100, 50)).save(source, format="PNG")

    webp = ImageGenService._convert_to_webp(None, source.getvalue())

    img = Image.open(io.BytesIO(webp))
    img.load()
    assert img.size == (24, 8)
    assert img.format == "WEBP"


def test_video_metadata_args_carry_the_same_standard_value():
    args = ffmpeg_metadata_args()
    assert "-metadata" in args
    assert any(TRAINED_ALGORITHMIC_MEDIA in a for a in args)
    # 이게 빠지면 mp4 muxer가 태그를 조용히 버린다.
    assert "use_metadata_tags" in args


def test_the_video_mux_passes_the_metadata_args():
    """mux는 이미 컨테이너를 다시 쓰므로 표시가 공짜다 — 붙어 있는지만 본다."""
    import inspect

    from app.domains.media.services.video_gen_service import VideoGenService

    src = inspect.getsource(VideoGenService._run_ffmpeg_mux)
    assert "ffmpeg_metadata_args()" in src

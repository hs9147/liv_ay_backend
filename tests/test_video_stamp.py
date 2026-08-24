"""나가는 영상 표식 — **실제 바이트로** 확인한다.

"굽는다"는 말만으로는 모자란다. 진짜 영상을 만들어 굽고, 프레임을 다시 꺼내
**아래쪽이 달라졌는지**와 **위쪽은 그대로인지**를 본다. 위쪽까지 달라지면 표식이
아니라 재인코딩 손실을 보고 있는 것이므로, 그 구분을 위해 무손실로 만든다.
"""
import asyncio
import os
import subprocess
import tempfile

import pytest
from PIL import Image

from app.shared.video_stamp import NOTICE, _mark_png, stamp_video


def _ffmpeg() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def _make_video(path: str, size: str = "320x240", seconds: int = 1) -> None:
    """단색 무손실 영상 — 굽기 전후 픽셀 비교가 가능해야 한다."""
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", f"color=c=0x3366CC:size={size}:rate=10:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-shortest", path],
        check=True,
    )


def _first_frame(video_path: str, png_path: str) -> Image.Image:
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-i", video_path,
         "-frames:v", "1", png_path],
        check=True,
    )
    return Image.open(png_path).convert("RGB")


def _stamp(video_bytes: bytes) -> bytes:
    return asyncio.run(stamp_video(video_bytes))


@pytest.fixture
def tmpdir_path():
    with tempfile.TemporaryDirectory() as d:
        yield d


def test_표식_png는_한글_글꼴_없이_그려진다():
    """도장이 영어 한 벌로 정해지면서 서버 이미지에 TTF를 심을 필요가 없어졌다."""
    png = _mark_png(720, 1280)

    img = Image.open(__import__("io").BytesIO(png))
    assert img.width > 0 and img.height > 0
    # 어두운 판이 깔려야 밝은 화면에서도 글자가 보인다.
    assert img.convert("RGBA").getpixel((0, 0))[3] > 0


def test_표식_크기는_짧은_축을_따른다():
    """폭에만 비례시키면 가로로 긴 영상에서 표식이 높이를 다 먹는다."""
    wide = _mark_png(1920, 240)
    tall = _mark_png(240, 1920)

    assert wide.__class__ is bytes and tall.__class__ is bytes
    w = Image.open(__import__("io").BytesIO(wide)).height
    t = Image.open(__import__("io").BytesIO(tall)).height
    assert w == t          # 짧은 축이 240으로 같으므로 표식도 같은 크기여야 한다


def test_영상_아래쪽에_표식이_찍히고_위쪽은_그대로다(tmpdir_path):
    src = os.path.join(tmpdir_path, "src.mp4")
    _make_video(src, size="320x240")
    with open(src, "rb") as f:
        original = f.read()

    stamped_bytes = _stamp(original)

    out = os.path.join(tmpdir_path, "out.mp4")
    with open(out, "wb") as f:
        f.write(stamped_bytes)
    before = _first_frame(src, os.path.join(tmpdir_path, "a.png"))
    after = _first_frame(out, os.path.join(tmpdir_path, "b.png"))

    assert after.size == before.size, "크기가 바뀌면 영상이 상한다"
    # 아래쪽 띠 — 무언가 찍혀 있어야 한다.
    assert after.crop((0, 200, 320, 240)).tobytes() != before.crop((0, 200, 320, 240)).tobytes()
    # 위쪽 띠 — 표식은 구석에 머문다.
    assert after.crop((0, 0, 320, 100)).tobytes() == before.crop((0, 0, 320, 100)).tobytes()


def test_소리가_남아_있다(tmpdir_path):
    """`-map 0:a?`를 빠뜨리면 소리가 조용히 사라진다 — 아무 데서도 실패하지 않는다."""
    src = os.path.join(tmpdir_path, "src.mp4")
    _make_video(src)
    with open(src, "rb") as f:
        original = f.read()

    out = os.path.join(tmpdir_path, "out.mp4")
    with open(out, "wb") as f:
        f.write(_stamp(original))

    proc = subprocess.run([_ffmpeg(), "-i", out], capture_output=True)
    assert "Audio:" in proc.stderr.decode(errors="ignore")


def test_파일_태그도_함께_지고_간다(tmpdir_path):
    """보이는 표식과 메타데이터는 서로 다른 구멍을 막는다 — 굽는다고 태그를 버리지 않는다."""
    src = os.path.join(tmpdir_path, "src.mp4")
    _make_video(src)
    with open(src, "rb") as f:
        original = f.read()

    out = os.path.join(tmpdir_path, "out.mp4")
    with open(out, "wb") as f:
        f.write(_stamp(original))

    proc = subprocess.run([_ffmpeg(), "-i", out], capture_output=True)
    assert "trainedAlgorithmicMedia" in proc.stderr.decode(errors="ignore")


def test_영상이_아닌_바이트는_조용히_통과시키지_않는다():
    """원본을 그대로 돌려주면 표식 없는 파일이 다운로드되고 부르는 쪽은 성공했다고 믿는다."""
    with pytest.raises(Exception):
        _stamp(b"not a video")


def test_문구는_영상이라고_말한다():
    """이미지 도장을 그대로 쓰면 영상을 이미지라고 말하게 된다."""
    assert "video" in NOTICE
    assert "LIV-AY" in NOTICE

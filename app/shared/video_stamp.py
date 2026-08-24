"""나가는 영상에 표식을 굽는다 (총괄 확정 2026-08 — 다운로드 시 워커에서 큐로 처리).

**생성 때가 아니라 다운로드 때 한다.** 저장된 원본은 무손실로 남고(재인코딩 SSIM
0.986은 되돌릴 수 없다), 100초 요청 예산이 걸린 생성 경로를 건드리지 않으며, 대사
유무와 무관하게 붙는다 — 지금 mux는 대사가 있고 TTS가 성공했을 때만 돌아서 조용한
영상에는 컨테이너 메타데이터조차 없다.

**왜 `drawtext`가 아닌가.** 백엔드가 실제로 쓰는 ffmpeg(`imageio_ffmpeg` 정적 빌드)에
그 필터가 **없다**. `--enable-libfreetype`이 붙어 있는데도 없다 — 글꼴 문제가 아니라
바이너리 문제다. 그래서 표식을 Pillow로 그려 `overlay`로 얹는다. 둘 다 이미 있는
의존성이고, Pillow 실패는 잡을 수 있어서 파이프라인을 죽이지 않는다.

도장이 영어 한 벌로 정해지면서(총괄 확정) **한글 글꼴을 심을 필요도 없어졌다** —
Pillow 기본 글꼴로 크기를 지정해 그린다.

모양은 앱이 이미지에 새기는 것과 맞춘다(`liv_ay_frontend/lib/services/
ai_notice_stamp.dart`) — 같은 작품에서 나온 그림과 영상이 다른 표식을 달면 그건 표식이
갈리는 것이다.
"""
import asyncio
import io
import os
import re
import tempfile

from PIL import Image, ImageDraw, ImageFont

from app.shared.ai_watermark import ffmpeg_metadata_args

# 영상용 문구. 이미지 도장은 `AI generated image by LIV-AY`이고, 영상에 그대로 쓰면
# 영상을 이미지라고 말하게 된다 — 명사만 바꾸고 형태는 같게 둔다.
NOTICE = "AI generated video by LIV-AY"

# 앱 쪽 값과 같다. 한쪽만 고치면 그림과 영상의 표식이 갈린다.
_FONT_RATIO = 0.04
_FONT_MIN, _FONT_MAX = 11, 48


def _mark_png(width: int, height: int) -> bytes:
    """짧은 축에 비례한 표식을 투명 배경 PNG로 그린다.

    **어두운 판을 깔고 흰 글자를 얹는다.** 밝은 화면 위에 흰 글자만 얹으면 표식이
    사라지고, 안 보이는 표시는 표시가 아니다.
    """
    short_side = min(width, height)
    font_size = int(max(_FONT_MIN, min(_FONT_MAX, short_side * _FONT_RATIO)))
    pad = max(1, font_size // 2)

    font = ImageFont.load_default(size=font_size)
    left, top, right, bottom = ImageDraw.Draw(
        Image.new("RGBA", (1, 1))).textbbox((0, 0), NOTICE, font=font)
    text_w, text_h = right - left, bottom - top

    img = Image.new("RGBA", (text_w + pad * 2, text_h + pad), (0, 0, 0, 153))
    ImageDraw.Draw(img).text((pad - left, pad // 2 - top), NOTICE,
                             font=font, fill=(255, 255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_SIZE_RE = re.compile(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})")


async def _probe_size(ffmpeg_exe: str, path: str) -> tuple[int, int]:
    """`ffmpeg -i` 출력에서 해상도를 읽는다 — 기존 길이 파싱과 같은 방식이다."""
    proc = await asyncio.create_subprocess_exec(
        ffmpeg_exe, "-i", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    match = _SIZE_RE.search(stderr.decode(errors="ignore"))
    if not match:
        raise ValueError("영상 해상도를 읽지 못했다")
    return int(match.group(1)), int(match.group(2))


async def stamp_video(video_bytes: bytes) -> bytes:
    """영상 오른쪽 아래에 [NOTICE]를 굽고 mp4 바이트를 돌려준다.

    **재인코딩이 일어난다**(실측 720×1280·5초에서 1.7 vCPU-초 / 최대 211MB). 그래서
    요청 안에서 돌리지 않고 워커가 큐에서 꺼내 처리한다.

    오디오는 다시 건드리지 않는다(`-c:a copy`) — 영상만 다시 그리면 되고, 소리까지
    재인코딩하면 손실이 한 번 더 생긴다.
    """
    import imageio_ffmpeg

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    with tempfile.TemporaryDirectory() as tmpdir:
        src = os.path.join(tmpdir, "in.mp4")
        mark = os.path.join(tmpdir, "mark.png")
        out = os.path.join(tmpdir, "out.mp4")

        def _write(path: str, data: bytes) -> None:
            with open(path, "wb") as f:
                f.write(data)

        await asyncio.to_thread(_write, src, video_bytes)
        width, height = await _probe_size(ffmpeg_exe, src)
        await asyncio.to_thread(_write, mark, _mark_png(width, height))

        pad = max(1, int(min(width, height) * _FONT_RATIO) // 2)
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_exe, "-y",
            "-i", src,
            "-i", mark,
            "-filter_complex", f"[0:v][1:v]overlay=W-w-{pad}:H-h-{pad}[v]",
            "-map", "[v]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "copy",
            # 보이는 표식과 별개로 파일 태그도 그대로 지고 간다 — 서로 다른 구멍을 막는다.
            *ffmpeg_metadata_args(),
            out,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise ValueError(f"ffmpeg stamp failed: {stderr.decode(errors='ignore')[:500]}")

        def _read() -> bytes:
            with open(out, "rb") as f:
                return f.read()

        return await asyncio.to_thread(_read)

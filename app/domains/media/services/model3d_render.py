"""별도 worker에서만 Blender를 실행한다. media-api는 이 바이너리가 필요 없다."""
import os
import subprocess
from pathlib import Path

from PIL import Image

from app.core.config import get_settings
from app.core.errors import AppError

VIEWS = ("front", "left", "back", "right")


def render_character_views(model_file: Path, output_dir: Path) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve().parents[1] / "rendering" / "character_views.py"
    settings = get_settings()
    command = [settings.model3d_blender_binary, "--background", "--factory-startup",
               "--disable-autoexec", "--threads", "4", "--python-exit-code", "1",
               "--python", str(script), "--", "--input", str(model_file.resolve()),
               "--output", str(output_dir.resolve())]
    # Blender에는 API 키·ADC 경로를 전달하지 않는다. GLB는 외부 리소스 없는 형식만 허용한다.
    env = {key: value for key, value in os.environ.items()
           if key in ("PATH", "HOME", "TMPDIR", "TEMP", "SYSTEMROOT", "LD_LIBRARY_PATH")}
    env["OMP_NUM_THREADS"] = "4"
    try:
        result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=settings.model3d_render_timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AppError("MODEL3D_RENDER_TIMEOUT") from exc
    except OSError as exc:
        raise AppError("MODEL3D_RENDERER_UNAVAILABLE") from exc
    if result.returncode:
        raise AppError("MODEL3D_RENDER_FAILED")
    files = {}
    for view in VIEWS:
        for name in (view, view + "_closeup"):
            path = output_dir / f"{name}.png"
            try:
                with Image.open(path) as image:
                    if image.format != "PNG" or image.mode != "RGBA" or image.size != (512, 768):
                        raise AppError("MODEL3D_INVALID_RENDER")
                    alpha = image.getchannel("A")
                    if alpha.getbbox() is None or alpha.histogram()[0] > image.width * image.height * 0.995:
                        raise AppError("MODEL3D_EMPTY_RENDER")
            except (OSError, ValueError) as exc:
                raise AppError("MODEL3D_INVALID_RENDER") from exc
            files[name] = path
    return files

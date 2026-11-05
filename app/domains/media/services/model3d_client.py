"""브라우저 렌더 교환 규격. 클라이언트 결과는 검수 전까지 신뢰하지 않는다."""
import io
import zipfile

from PIL import Image

from app.core.errors import AppError

CLIENT_RENDER_VERSION = "three-186-v1"
CLIENT_MAX_GLB_BYTES = 32 * 1024 * 1024
MAX_BUNDLE_BYTES = 16 * 1024 * 1024
MAX_PNG_BYTES = 2 * 1024 * 1024
RENDER_NAMES = tuple(name for view in ("front", "left", "back", "right")
                     for name in (view, view + "_closeup"))


def validate_render_bundle(data: bytes) -> dict[str, bytes]:
    if len(data) > MAX_BUNDLE_BYTES:
        raise AppError("MODEL3D_FILE_TOO_LARGE")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            files = bundle.infolist()
            expected = {name + ".png" for name in RENDER_NAMES}
            if len(files) != 8 or {f.filename for f in files} != expected:
                raise AppError("MODEL3D_INVALID_RENDER_BUNDLE")
            result = {}
            for entry in files:
                if entry.file_size > MAX_PNG_BYTES or entry.flag_bits & 1:
                    raise AppError("MODEL3D_INVALID_RENDER_BUNDLE")
                raw = bundle.read(entry)
                with Image.open(io.BytesIO(raw)) as image:
                    if image.format != "PNG" or image.mode != "RGBA" or image.size != (512, 768):
                        raise AppError("MODEL3D_INVALID_RENDER")
                    image.load()
                    alpha = image.getchannel("A")
                    if alpha.getbbox() is None or alpha.histogram()[0] > image.width * image.height * 0.995:
                        raise AppError("MODEL3D_EMPTY_RENDER")
                    # 사용자 메타데이터를 버리고 픽셀만 저장한다. GLB와의 일치는 별도 검수한다.
                    clean = Image.frombytes("RGBA", image.size, image.tobytes())
                    output = io.BytesIO()
                    clean.save(output, format="PNG")
                    result[entry.filename[:-4]] = output.getvalue()
            return result
    except AppError:
        raise
    except (OSError, ValueError, RuntimeError, EOFError, NotImplementedError,
            zipfile.BadZipFile, Image.DecompressionBombError) as exc:
        raise AppError("MODEL3D_INVALID_RENDER_BUNDLE") from exc

"""기기 통합 테스트의 합성 ZIP을 운영 검증기로 검사한다. loopback에만 실행한다."""
import argparse
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request

from app.domains.media.services.model3d_client import validate_render_bundle


def app_for(output: Path):
    app = FastAPI(docs_url=None, redoc_url=None)

    @app.post("/artifacts/{platform}")
    async def receive(platform: str, request: Request):
        if platform not in ("android", "ios"):
            raise HTTPException(404)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 1024 * 1024:
                raise HTTPException(413)
            data.extend(chunk)
        views = validate_render_bundle(bytes(data))
        folder = output / platform
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "renders.zip").write_bytes(data)
        for name, png in views.items():
            (folder / f"{name}.png").write_bytes(png)
        print(f"NATIVE_VALIDATED platform={platform} pngs={len(views)} zip_bytes={len(data)}", flush=True)
        return {"validated": len(views)}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    uvicorn.run(app_for(args.output), host="127.0.0.1", port=8768, access_log=False)

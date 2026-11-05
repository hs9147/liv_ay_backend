"""Cloud Tasks 전용 비공개 CPU 렌더 worker. 사용자 요청 수명 밖에서 완료한다."""
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, HTTPException

from app.core.firebase import init_firebase, get_db
from app.core.internal_auth import verify_internal_caller
from app.domains.media.services.model3d_service import CharacterModel3DService, Model3DRetry


@asynccontextmanager
async def lifespan(app):
    init_firebase()
    yield


app = FastAPI(title="Liv-ay 3D worker", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.post("/internal/model3d/{job_id}")
async def process(job_id: str, caller: str = Depends(verify_internal_caller)):
    try:
        await CharacterModel3DService(get_db()).process(job_id)
    except Model3DRetry as exc:
        raise HTTPException(status_code=503, detail={"code": str(exc)}) from exc
    return {"accepted": True, "job_id": job_id}

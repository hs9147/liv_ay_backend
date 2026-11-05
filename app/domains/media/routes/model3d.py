"""3D 생성은 관리자만, 검수·상태·적용은 해당 콘텐츠의 작가/관리자만 접근한다."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.core.dependencies import get_current_user, get_admin_user, AuthenticatedUser
from app.core.errors import AppError, error_detail
from app.core.firebase import get_db
from app.domains.media.services.model3d_service import CharacterModel3DService
from app.models.model3d import CharacterModel3DRequest, ApplyModel3DRequest, RecoverModel3DRequest
from app.domains.media.services.model3d_client import CLIENT_RENDER_VERSION, MAX_BUNDLE_BYTES

router = APIRouter(prefix="/model3d", tags=["model3d"])


def service():
    return CharacterModel3DService(get_db())


def fail(exc):
    status = 403 if exc.code == "ACCESS_DENIED" else 404 if exc.code in (
        "CONTENT_NOT_FOUND", "CHARACTER_NOT_FOUND", "MODEL3D_NOT_FOUND") else 409
    if exc.code in ("MODEL3D_DISABLED", "MODEL3D_WORKER_NOT_CONFIGURED", "PROVIDER_NOT_CONFIGURED", "MODEL3D_QUEUE_UNAVAILABLE"):
        status = 503
    if exc.code == "MODEL3D_FILE_TOO_LARGE":
        status = 413
    if exc.code in ("MODEL3D_INVALID_RENDER_BUNDLE", "MODEL3D_INVALID_RENDER", "MODEL3D_EMPTY_RENDER"):
        status = 422
    return HTTPException(status_code=status, detail=error_detail(exc))


@router.post("/characters", status_code=202)
async def create_character_model(body: CharacterModel3DRequest,
                                 user: AuthenticatedUser = Depends(get_admin_user)):
    try:
        return await service().create(user.uid, body, is_admin=True)
    except AppError as exc:
        raise fail(exc) from exc


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return service().get(job_id, user.uid, user.is_admin)
    except AppError as exc:
        raise fail(exc) from exc


@router.post("/jobs/{job_id}/resume", status_code=202)
async def resume_job(job_id: str, user: AuthenticatedUser = Depends(get_admin_user)):
    try:
        return await service().resume(job_id, user.uid, is_admin=True)
    except AppError as exc:
        raise fail(exc) from exc


@router.post("/jobs/{job_id}/advance", status_code=202)
async def advance_job(job_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await service().advance(job_id, user.uid, is_admin=user.is_admin)
    except AppError as exc:
        raise fail(exc) from exc


@router.get("/jobs/{job_id}/model", response_class=Response,
            responses={200: {"content": {"model/gltf-binary": {"schema": {"type": "string", "format": "binary"}}}}})
async def download_client_model(job_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        data = await service().read_client_model(job_id, user.uid, is_admin=user.is_admin)
        return Response(data, media_type="model/gltf-binary", headers={"Cache-Control": "private, no-store"})
    except AppError as exc:
        raise fail(exc) from exc


@router.put("/jobs/{job_id}/renders", openapi_extra={"requestBody": {"required": True,
    "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}})
async def upload_client_renders(job_id: str, request: Request,
        model_sha256: str = Query(pattern=r"^[a-f0-9]{64}$"),
        profile: str = Query(default=CLIENT_RENDER_VERSION, max_length=80),
        user: AuthenticatedUser = Depends(get_current_user)):
    svc = service()
    try:
        # 업로드를 읽기 전에 권한/작업/원본을 확인한다. 압축 전후 크기를 각각 제한한다.
        svc.client_job(job_id, model_sha256, profile, user.uid, user.is_admin)
        if request.headers.get("content-type", "").split(";")[0] != "application/zip":
            raise AppError("MODEL3D_INVALID_RENDER_BUNDLE")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BUNDLE_BYTES:
                raise AppError("MODEL3D_FILE_TOO_LARGE")
            body.extend(chunk)
        return await svc.upload_client_renders(job_id, model_sha256, profile, bytes(body),
                                               user.uid, is_admin=user.is_admin)
    except AppError as exc:
        raise fail(exc) from exc


@router.post("/jobs/{job_id}/recover", status_code=202)
async def recover_job(job_id: str, body: RecoverModel3DRequest,
                      user: AuthenticatedUser = Depends(get_admin_user)):
    try:
        return await service().recover(job_id, body.provider_request_id, user.uid, is_admin=True)
    except AppError as exc:
        raise fail(exc) from exc


@router.post("/jobs/{job_id}/apply")
async def apply_job(job_id: str, body: ApplyModel3DRequest,
                    user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return service().apply(job_id, body.front_view, user.uid, is_admin=user.is_admin)
    except AppError as exc:
        raise fail(exc) from exc


@router.delete("/jobs/{job_id}")
async def delete_job_assets(job_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return await service().delete_assets(job_id, user.uid, is_admin=user.is_admin)
    except AppError as exc:
        raise fail(exc) from exc


@router.delete("/contents/{content_id}/characters/{character_id}/binding")
async def clear_binding(content_id: str, character_id: str,
                        user: AuthenticatedUser = Depends(get_current_user)):
    try:
        return service().clear_binding(content_id, character_id, user.uid, is_admin=user.is_admin)
    except AppError as exc:
        raise fail(exc) from exc

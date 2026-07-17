"""Studio 프로젝트 CRUD 라우트 — /api/v1/studio/projects.

게이트 배정 (아키텍처 설계 v1.0 §3.2/§3.3):
조회 = require_studio_read (만료 사용자 읽기 전용 허용), 생성·편집·삭제 = require_pro.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.dependencies import AuthenticatedUser
from app.core.errors import error_detail
from app.core.firebase import get_db
from app.domains.studio.deps import require_pro, require_studio_read
from app.domains.studio.services.project_service import StudioProjectService
from app.models.studio import (
    StudioProjectCreateRequest,
    StudioProjectDetail,
    StudioProjectSummary,
    StudioProjectUpdateRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/studio", tags=["studio"])

_NOT_FOUND_CODES = {"STUDIO_PROJECT_NOT_FOUND"}


def get_project_service() -> StudioProjectService:
    return StudioProjectService(get_db())


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, PermissionError):
        return HTTPException(status_code=403, detail=error_detail(e))
    status = 404 if getattr(e, "code", None) in _NOT_FOUND_CODES else 400
    return HTTPException(status_code=status, detail=error_detail(e))


@router.get("/projects", response_model=list[StudioProjectSummary])
async def list_projects(
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    return get_project_service().list_projects(current_user.uid)


@router.post("/projects", response_model=StudioProjectDetail, status_code=201)
async def create_project(
    req: StudioProjectCreateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        return get_project_service().create_project(current_user.uid, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.get("/projects/{project_id}", response_model=StudioProjectDetail)
async def get_project(
    project_id: str,
    current_user: AuthenticatedUser = Depends(require_studio_read),
):
    try:
        return get_project_service().get_project(current_user.uid, project_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.patch("/projects/{project_id}", response_model=StudioProjectDetail)
async def update_project(
    project_id: str,
    req: StudioProjectUpdateRequest,
    current_user: AuthenticatedUser = Depends(require_pro),
):
    try:
        return get_project_service().update_project(current_user.uid, project_id, req)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: str,
    confirm: bool = Query(default=False, description="즉시 영구 삭제 확인 (A-2)"),
    current_user: AuthenticatedUser = Depends(require_pro),
):
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail={"code": "STUDIO_DELETE_CONFIRM_REQUIRED", "params": {}},
        )
    try:
        get_project_service().delete_project(current_user.uid, project_id)
    except (ValueError, PermissionError) as e:
        raise _http_error(e)
    return {"message": "프로젝트가 영구 삭제되었습니다.", "project_id": project_id}

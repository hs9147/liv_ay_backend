"""② livay-studio-api 조립 — 별도 Cloud Run 배포 단위 (분산 체제 v1.0 Step 1, D15).

기존 ① app-api(entrypoints/app_api.py) 프로세스에는 스튜디오 라우트를 추가하지 않는다.
전 라우트에 Pro 접근 게이트(A-1)가 걸린다 — app/domains/studio/deps.py.
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.firebase import init_firebase
from app.domains.studio.routes import graph_nodes, nodes, projects

logging.basicConfig(
    level=logging.DEBUG if get_settings().debug else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting Liv-ay Studio API [{settings.app_env}]")
    init_firebase()
    logger.info("Firebase initialized")
    yield
    logger.info("Shutting down Liv-ay Studio API")


app = FastAPI(
    title="Liv-ay Studio API",
    version="0.1.0",
    description="Liv-ay Studio (OSMU 트랜스미디어 스튜디오) API",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url=None,
    lifespan=lifespan,
)

# CORS — Studio 웹 오리진 한정 (아키텍처 설계 v1.0 AD6). 앱 오리진과 분리 운영.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.studio_origins_list,
    allow_origin_regex=None if settings.is_production else r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept", "Origin", "Idempotency-Key"],
)

# v3.0 노드 그래프 (확정 모델) — top-level studio_nodes
app.include_router(graph_nodes.router, prefix="/api/v1")
# 발행 파이프라인 이관까지 병존하는 프로젝트 종속 라우트 (v1.0)
app.include_router(projects.router, prefix="/api/v1")
app.include_router(nodes.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "healthy"}

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import logging

from app.core.config import get_settings
from app.core.firebase import init_firebase
from app.routes import auth, content, game, image, credit, admin, media, multi
from app.routes import audio as audio_router, shop as shop_router
from app.routes import content_stream, support, admin_background_routes

logging.basicConfig(
    level=logging.DEBUG if get_settings().debug else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """서버 시작/종료 시 실행"""
    logger.info(f"Starting Liv-ay backend [{settings.app_env}]")
    init_firebase()
    logger.info("Firebase initialized")
    yield
    logger.info("Shutting down Liv-ay backend")


app = FastAPI(
    title="Liv-ay API",
    version="0.1.0",
    description="비주얼 노벨 게임 플랫폼 API",
    docs_url="/docs" if not settings.is_production else None,  # 운영환경 Swagger 비공개
    redoc_url=None,
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins_list,
    allow_origin_regex=None if settings.is_production else r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    # allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 라우터 등록
app.include_router(auth.router,    prefix="/api/v1")
app.include_router(content.router, prefix="/api/v1")
app.include_router(game.router,    prefix="/api/v1")
app.include_router(image.router,   prefix="/api/v1")
app.include_router(credit.router,  prefix="/api/v1")
app.include_router(admin.router,   prefix="/api/v1")
app.include_router(media.router,       prefix="/api/v1")
app.include_router(audio_router.router, prefix="/api/v1")
app.include_router(shop_router.router,  prefix="/api/v1")
app.include_router(multi.router,        prefix="/api/v1")
app.include_router(content_stream.router, prefix="/api/v1")
app.include_router(support.router,        prefix="/api/v1")
app.include_router(admin_background_routes.router, prefix="/api/v1")


@app.get("/")
async def root():
    return {"service": "liv-ay-backend", "version": "0.1.0"}


@app.get("/health")
async def health():
    return {"status": "healthy"}

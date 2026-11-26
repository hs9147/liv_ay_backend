import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.firebase import init_firebase
from app.core.idempotency import install_idempotency
from app.core.observability import configure_logging, install_request_observability
from app.domains.game.routes import game, multi
from app.domains.content.routes import content, content_stream, deeplink
from app.domains.commerce.routes import credit
from app.domains.commerce.routes import shop as shop_router
from app.domains.trust.routes import auth, admin, support
from app.domains.play import routes as play_routes
from app.domains.canon import routes as canon_routes

settings = get_settings()
configure_logging("app-api", debug=settings.debug, project_id=settings.gcp_project_id)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """서버 시작/종료 시 실행"""
    logger.info(f"Starting Liv-ay backend [{settings.app_env}]")
    init_firebase()
    logger.info("Firebase initialized")
    # POSTGRES_DSN이 있을 때만 풀을 만든다(없으면 Supabase 경로).
    from app.core.database import close_db, init_db
    await init_db()
    yield
    await close_db()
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
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept", "Origin", "Idempotency-Key"],
)

# 요청 관측 — id·지연·상태코드를 구조화 로그로 (Cloud Logging/Trace 상관)
install_request_observability(app, "app-api")

# AI 호출 등 처리 시간이 길어 백그라운드 전환 중 타임아웃/네트워크 오류가 나기 쉬운
# 엔드포인트만 Idempotency-Key 캐싱 대상으로 삼는다.
#
# **생성 엔드포인트는 여기 없다** — media-api로 옮겨 갔고, 이 보호도 그쪽에 같이
# 걸어 뒀다(media_api.py). 옮기면서 안 따라갔으면 재시도 한 번에 보석이 두 번 빠진다.
_IDEMPOTENT_PATHS = {
    "/api/v1/play/turn",
    "/api/v1/game/next",
    "/api/v1/game/hint",
}


def _is_idempotent_path(path: str) -> bool:
    if path in _IDEMPOTENT_PATHS:
        return True
    return path.startswith("/api/v1/multi/") and (path.endswith("/next") or path.endswith("/solo"))


install_idempotency(app, _is_idempotent_path)


# 라우터 등록
app.include_router(auth.router,    prefix="/api/v1")
app.include_router(content.router, prefix="/api/v1")
app.include_router(game.router,    prefix="/api/v1")
app.include_router(play_routes.router, prefix="/api/v1")
app.include_router(canon_routes.router, prefix="/api/v1")
app.include_router(credit.router,  prefix="/api/v1")
app.include_router(admin.router,   prefix="/api/v1")
# media 라우트(image·media·audio·generation)는 **여기 없다.** 전부 media-api가
# 가진다 — 그래야 이 이미지가 requirements/media.txt를 지지 않는다(③ 분리 B단계 종료).
# 앱은 MEDIA_API_BASE_URL로 그쪽을 직접 부른다.
app.include_router(shop_router.router,  prefix="/api/v1")
app.include_router(multi.router,        prefix="/api/v1")
app.include_router(content_stream.router, prefix="/api/v1")
app.include_router(support.router,        prefix="/api/v1")
app.include_router(deeplink.router)


@app.get("/")
async def root():
    return {"service": "liv-ay-backend", "version": "0.1.0"}


@app.get("/health")
async def health():
    return {"status": "healthy"}

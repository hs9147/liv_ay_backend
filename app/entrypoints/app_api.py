import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

from app.core.config import get_settings
from app.core.firebase import init_firebase, get_db
from app.core.idempotency import get_cached_response, save_cached_response
from app.core.observability import configure_logging, install_request_observability
from app.domains.game.routes import game, multi
from app.domains.content.routes import content, content_stream, deeplink
from app.domains.media.routes import generation, image, media
from app.domains.media.routes import audio as audio_router
from app.domains.commerce.routes import credit
from app.domains.commerce.routes import shop as shop_router
from app.domains.trust.routes import auth, admin, support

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
_IDEMPOTENT_PATHS = {
    "/api/v1/game/next",
    "/api/v1/game/hint",
    "/api/v1/game/generate/image",
    "/api/v1/game/generate/video",
    "/api/v1/image/generate/character",
    "/api/v1/image/generate/character/closeup",
    "/api/v1/content/generate/cover",
    "/api/v1/audio/bgm/generate",
}


def _is_idempotent_path(path: str) -> bool:
    if path in _IDEMPOTENT_PATHS:
        return True
    return path.startswith("/api/v1/multi/") and (path.endswith("/next") or path.endswith("/solo"))


@app.middleware("http")
async def idempotency_middleware(request: Request, call_next):
    """Idempotency-Key 헤더로 동일 요청 재시도 시 캐시된 응답을 그대로 반환.
    클라이언트가 백그라운드 전환 등으로 타임아웃/네트워크 오류를 겪고 같은 키로
    재요청할 때, AI 재호출이나 크레딧 이중 차감 없이 직전 결과를 돌려준다."""
    key = request.headers.get("Idempotency-Key")
    if not key or request.method != "POST" or not _is_idempotent_path(request.url.path):
        return await call_next(request)

    db = get_db()
    cached = get_cached_response(db, key)
    if cached is not None:
        return Response(
            content=json.dumps(cached["body"]),
            status_code=cached["status_code"],
            media_type="application/json",
        )

    response = await call_next(request)
    if response.status_code < 400:
        body = b""
        async for chunk in response.body_iterator:
            body += chunk
        try:
            save_cached_response(
                db, key, response.status_code, json.loads(body),
                endpoint=request.url.path  # 응답 검증용 엔드포인트 전달
            )
        except Exception:
            pass
        return Response(
            content=body,
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.media_type,
        )
    return response


# 라우터 등록
app.include_router(auth.router,    prefix="/api/v1")
app.include_router(content.router, prefix="/api/v1")
app.include_router(game.router,    prefix="/api/v1")
app.include_router(image.router,   prefix="/api/v1")
app.include_router(credit.router,  prefix="/api/v1")
app.include_router(admin.router,   prefix="/api/v1")
app.include_router(media.router,       prefix="/api/v1")
# 생성 엔드포인트 — 경로는 `/game/generate/*`·`/content/generate/cover` 그대로다.
# 배포된 앱이 그 주소로 부르고 있어서 바꾸지 않았다(media/routes/generation.py 서문).
app.include_router(generation.scene_router, prefix="/api/v1")
app.include_router(generation.cover_router, prefix="/api/v1")
app.include_router(audio_router.router, prefix="/api/v1")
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

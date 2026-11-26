"""③ livay-media-api 조립 — 별도 Cloud Run 배포 단위 (총괄 확정 2026-08).

**왜 나눴나.** 여기 도는 것은 AI 생성과 인코딩이다. 표식 굽기 하나가 **최대 211MB /
1.7 vCPU-초**를 쓰는데(720×1280·5초 실측), app-api는 `512Mi / CPU 1 / 동시 80`이다 —
두 건이 겹치면 인스턴스가 넘어가고 **그 인스턴스의 결제 요청 80건이 함께 죽는다.**
분산 체제 v1.0 §5 기준 넷 중 셋이 여기 걸린다:

1. **스케일 프로파일** — 수 초~수십 초 생성 대 ms급 나머지.
2. **배포 주기** — 프로바이더가 7종(replicate·fal·seedance·veo·kling·runway·pika)이고
   교체가 잦다. 지금은 그 한 줄 바꾸자고 결제가 도는 서비스를 다시 배포한다.
3. **장애 격리** — 위의 OOM 반경.

**④ 의존성 무게는 아직 진행 중이다.** `content`·`game`이 라우터에 들고 있던 생성
엔드포인트는 여기로 옮겼고(`routes/generation.py`), `game`의 배경 풀 조회는
`app/shared`로 올렸다. 남은 in-process 호출은 둘이다: `game`의 풀 굽기(위임
경로는 있고 `MEDIA_API_URL`이 비면 직접 굽는다)와 `studio`의 에셋 생성.
**넷 다 끊겨야** app-api 이미지에서 `requirements/media.txt`가 빠진다 —
`docs/media-api-split-review-v1.0.md` B단계.

**잡(Cloud Run Job)이 아니라 서비스다.** 처음에는 표식을 잡 큐로 밀었다가 숫자를 놓고
되돌렸다: 인코딩 1.7초를 미루려고 스케줄 대기 평균 30초를 물리고 있었다. 요청 수명
(100초)을 넘지 않는 일에 잡은 과하다. 잡이 정당해지는 것은 쇼츠 최종 인코딩(60초
영상 ≈ 20초)이나 배치 익스포트 때다(C9).
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.firebase import init_firebase
from app.core.idempotency import install_idempotency
from app.core.observability import configure_logging, install_request_observability
from app.domains.media.routes import audio, canon_media, generation, image, internal, media, model3d

settings = get_settings()
configure_logging("media-api", debug=settings.debug, project_id=settings.gcp_project_id)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting Liv-ay Media API [{settings.app_env}]")
    init_firebase()
    logger.info("Firebase initialized")
    yield
    logger.info("Shutting down Liv-ay Media API")


app = FastAPI(
    title="Liv-ay Media API",
    version="0.1.0",
    description="Liv-ay 미디어 생성·표식 API",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url=None,
    lifespan=lifespan,
)

# 앱 + Studio(3D 렌더 제작). 서버 권한 검사는 각 라우트에서 유지한다.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(settings.origins_list + settings.studio_origins_list)),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=[
        "Content-Type", "Authorization", "Accept", "Origin", "Idempotency-Key", "X-Request-Id",
    ],
)

install_request_observability(app, "media-api")

# **생성은 재시도 한 번에 보석이 두 번 빠질 수 있는 자리다.** 앱은 네트워크 오류 때
# 같은 Idempotency-Key로 즉시 한 번 다시 부른다 — 그 보호가 app-api에 있었는데,
# 라우트가 이리 왔으니 보호도 같이 와야 한다. 안 따라오면 사용자가 그림 하나 값으로
# 두 번 낸다. 구현은 core에 하나, 경로만 여기서 정한다.
_IDEMPOTENT_PATHS = {
    "/api/v1/game/generate/image",
    "/api/v1/game/generate/video",
    "/api/v1/image/generate/character",
    "/api/v1/image/generate/character/closeup",
    "/api/v1/content/generate/cover",
    "/api/v1/audio/bgm/generate",
}

install_idempotency(app, _IDEMPOTENT_PATHS.__contains__)

# **라우터를 복사하지 않고 같은 것을 마운트한다**(결정 32). app-api에서도 같은 모듈이
# 돌고 있고, 그건 `content`·`game`이 이미지 생성을 in-process로 부르기 때문이다.
app.include_router(image.router, prefix="/api/v1")
app.include_router(media.router, prefix="/api/v1")
app.include_router(model3d.router, prefix="/api/v1")
# 생성 엔드포인트 — 경로는 `/game/generate/*`·`/content/generate/cover` 그대로다.
# 배포된 앱이 그 주소로 부르고 있어서 바꾸지 않았다(media/routes/generation.py 서문).
app.include_router(generation.scene_router, prefix="/api/v1")
app.include_router(generation.cover_router, prefix="/api/v1")
app.include_router(audio.router, prefix="/api/v1")
app.include_router(canon_media.router, prefix="/api/v1")
# 내부 호출 전용 — app-api가 서비스 계정 토큰으로 부른다. app-api에는 마운트하지
# 않는다(자기 자신을 부를 일이 없다: MEDIA_API_URL이 비면 in-process로 간다).
app.include_router(internal.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "healthy"}

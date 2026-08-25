"""⑥ livay-world-api 조립 — 별도 Cloud Run 배포 단위 (liv_ay_world ADR-019).

studio-api 선례를 따른다: 코드는 이 모노레포에 두고 entrypoint가 라우터를 조립해
컨테이너만 따로 빌드한다 (모듈러 모놀리스 + 배포 분리).

호출자는 **liv_ay_world Unity 앱**이다. 브라우저가 아니므로 CORS 미들웨어를 두지 않는다 —
필요해지는 시점은 studio가 WebGL 프리뷰로 연계할 때이고, 그때 studio 오리진 규칙을
그대로 가져온다.

세계 레지스트리는 등록·조회·접근 판정까지 있다. 하역·부활·이동은 뒤 슬라이스다.
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.firebase import init_firebase
from app.domains.world.routes import events, maintenance, scenes, worlds

logging.basicConfig(
    level=logging.DEBUG if get_settings().debug else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting Liv-ay World API [{settings.app_env}]")
    init_firebase()
    logger.info("Firebase initialized")
    yield
    logger.info("Shutting down Liv-ay World API")


app = FastAPI(
    title="Liv-ay World API",
    version="0.1.0",
    description="liv_ay_world (Unity 월드 런타임) 서버 측 API",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url=None,
    lifespan=lifespan,
)

app.include_router(worlds.router, prefix="/api/v1")
app.include_router(events.router, prefix="/api/v1")
app.include_router(maintenance.router, prefix="/api/v1")
app.include_router(scenes.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "healthy"}

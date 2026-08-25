"""⑤ livay-universe-api 조립 — universe 앱이 보는 배포 단위.

분산 체제 v1.0 §5의 판정 기준 네 가지에 전부 걸려서 나눈다:

1. **스케일 프로파일** — 여기 있는 것은 목록·상세·평가, 전부 ms급 읽기다. app-api에는
   수십 초짜리 AI 생성이 섞여 있고, 그 트래픽이 튀면 게임 목록도 같이 느려진다.
2. **배포 주기** — app-api는 상용 개시로 들어가 릴리스 통제를 받는다. universe는 아직
   만들어지는 중이라 매일 바뀐다. 게임 섹션 한 줄 고치자고 결제가 도는 서비스를 다시
   배포할 이유가 없다.
3. **의존성 무게** — 여기 필요한 것은 Firestore뿐이라 base만 깐다
   (Dockerfile.universe). app-api도 그 뒤 media를 덜어 base+ai로 줄었고, 그림·영상은
   media-api가 진다 — 그래도 genai(장면 생성)만큼의 차이는 남는다.
4. **장애 격리** — 아직 출시하지 않은 제품이 매출 경로와 같은 인스턴스 풀을 나눠 쓸
   이유가 없다.

**재화·결제는 여기 오지 않는다.** universe 앱의 상점·지갑은 app-api를 직접 부른다.
지갑에 네트워크 경계를 넣는 순간 분산 트랜잭션이 되고, 그건 분산 체제 검토서가
마이크로서비스 전면 전환을 기각한 바로 그 이유다(§1.3). 클라이언트가 baseUrl 두 개를
드는 편이 그것보다 훨씬 싸다.
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.firebase import init_firebase
from app.core.observability import configure_logging, install_request_observability
from app.domains.content.routes import comics, community, ebooks, reels
from app.domains.studio.routes import boardgame_packages

settings = get_settings()
configure_logging("universe-api", debug=settings.debug, project_id=settings.gcp_project_id)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting Liv-ay Universe API [{settings.app_env}]")
    init_firebase()
    logger.info("Firebase initialized")
    yield
    logger.info("Shutting down Liv-ay Universe API")


app = FastAPI(
    title="Liv-ay Universe API",
    version="0.1.0",
    description="Liv-ay Universe (books/reels/games/community/shop) 앱 API",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url=None,
    lifespan=lifespan,
)

# universe는 네이티브 앱이라 CORS가 필요 없지만, 웹 빌드가 같은 오리진 정책을 쓰므로
# 앱 오리진을 그대로 따른다.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins_list,
    allow_origin_regex=None if settings.is_production else r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept", "Origin", "Idempotency-Key"],
)

install_request_observability(app, "universe-api")

# 발행된 보드게임 패키지 — 목록·수신·평가. Unity 런타임이 붙는 곳도 여기다.
# 라우터가 domains/studio에 있는 사정은 그 모듈 주석 참조(발행 서비스와 문서 구조를
# 공유하며, domains 간 직접 import는 .importlinter가 막는다).
app.include_router(boardgame_packages.router, prefix="/api/v1")

# community 열람 — 작가 페이지·작품 페이지 (결정 21). `contents_public`만 읽는 투영이라
# 게임 페이로드가 여기로 나오지 않는다. app-api는 이미 /content/*를 갖고 있으므로
# 붙이지 않는다 — 같은 스키마에 두 번째 표면을 만들지 않는다(결정 32).
app.include_router(community.router, prefix="/api/v1")

# 전자책 — studio 산출물이 universe로 이어지는 첫 번째 콘텐츠 축(총괄 확정 2026-08).
# 발행은 studio-api, 읽기·공개 전환은 여기 — 읽는 앱이 universe라서 그 자리로 갔다.
app.include_router(ebooks.router, prefix="/api/v1")
# 웹툰·쇼츠 — 전자책과 같은 자리. studio가 발행한 것을 여기서 처음 읽는다
# (이 둘이 없는 동안 발행물은 아무도 못 봤다).
app.include_router(comics.router, prefix="/api/v1")
app.include_router(reels.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "healthy"}

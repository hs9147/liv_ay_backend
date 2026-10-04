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
from app.core.observability import configure_logging, install_request_observability
from app.domains.media.routes import audio
from app.domains.media.services.tts_service import TTSService
from app.shared.reel_tts import register_reel_synthesizer
from app.domains.studio.routes import (
    admin,
    archive,
    boardgames,
    client_errors,
    graph_nodes,
    reel_audio,
    vn_preview,
)

# 스튜디오 발행(work 노드 → contents_*)은 콘텐츠 생성을 shared 포트로 호출한다.
# 도메인끼리 직접 import하지 않으므로 구현 연결은 이 조립 지점의 책임이다.
# (이 배포 단위는 content 라우터를 마운트하지 않아 등록이 저절로 일어나지 않는다)
from app.domains.content.services.content_service import (
    create_content_for_publishing,
    evaluate_content_for_studio,
    register_content_for_studio,
    prepare_content_for_preview,
)
from app.domains.content.services.comic_service import publish_comic_for_studio
from app.domains.content.services.ebook_service import publish_ebook_for_studio
from app.domains.content.services.reel_service import publish_reel_for_studio
from app.shared.content_publishing import (
    register_comic_publisher,
    register_content_creator,
    register_content_evaluator,
    register_content_registrar,
    register_ebook_publisher,
    register_reel_publisher,
)

from app.domains.game.services.studio_preview_service import StudioPreviewGameService
from app.shared.vn_preview import register_vn_preview


async def _start_vn_preview(db, uid, work_id, payload):
    public, private = prepare_content_for_preview(uid, payload)
    return await StudioPreviewGameService(db, uid).start_preview(work_id, public, private)


async def _next_vn_preview(db, uid, session_id, choice_id, custom_text):
    return await StudioPreviewGameService(db, uid).next_preview(session_id, choice_id, custom_text)


def _delete_vn_preview(db, uid, session_id):
    return StudioPreviewGameService(db, uid).delete_preview(session_id)


register_vn_preview(_start_vn_preview, _next_vn_preview, _delete_vn_preview)

register_reel_synthesizer(TTSService().synthesize)
register_content_creator(create_content_for_publishing)
register_content_evaluator(evaluate_content_for_studio)
register_content_registrar(register_content_for_studio)
register_ebook_publisher(publish_ebook_for_studio)
register_comic_publisher(publish_comic_for_studio)
register_reel_publisher(publish_reel_for_studio)

settings = get_settings()
configure_logging("studio-api", debug=settings.debug, project_id=settings.gcp_project_id)
logger = logging.getLogger(__name__)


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
    # X-Request-Id는 Studio 웹이 호출마다 실어 보낸다(관측 상관 키). 여기 없으면
    # preflight가 400으로 끊겨 요청이 아예 나가지 못한다 — 서버 오류가 아니라
    # 브라우저 차단이라, 화면에는 403도 뜨지 않고 그냥 아무것도 안 된다.
    allow_headers=[
        "Content-Type", "Authorization", "Accept", "Origin", "Idempotency-Key", "X-Request-Id",
    ],
)

# 요청 관측 — id·지연·상태코드를 구조화 로그로 (Cloud Logging/Trace 상관)
install_request_observability(app, "studio-api")

# v3.0 노드 그래프 (확정 모델) — top-level studio_nodes
app.include_router(graph_nodes.router, prefix="/api/v1")
app.include_router(vn_preview.router, prefix="/api/v1")

# 웹 오류 수집 — 브라우저에서만 보이던 오류를 서버 로그로 (관측)
app.include_router(client_errors.router, prefix="/api/v1")

# 보드게임 프로젝트 (boardgame-runtime-final §5) — Game Definition 초안 저장소
app.include_router(boardgames.router, prefix="/api/v1")

# 운영 — 탈퇴자 Studio 데이터 삭제 (A-2). app-api가 표식을 남기고 여기가 읽는다:
# shared는 domains를 import할 수 없고 서비스 간 동기 HTTP도 막혀 있어, 경계를
# 넘는 길은 공유 데이터 계층뿐이다.
app.include_router(admin.router, prefix="/api/v1")

# 재구독 복원 (A-2 ②) — 이관본이 있는지 보고, 있으면 되살린다.
app.include_router(archive.router, prefix="/api/v1")

# 오디오 — 에디터가 BGM 카탈로그(`GET /audio/catalog`)를 읽는다. 발행 전 작품에는
# 트랙을 만들 수단이 없고(생성은 발행된 content_id를 요구한다), 작가가 이미 가진 것
# 중에서 고르는 것이 지금 할 수 있는 전부다.
#
# **라우터를 복사하지 않고 같은 것을 마운트한다**(결정 32). 대가는 알고 쓴다: 이 모듈이
# 바뀌면 app-api와 studio-api가 함께 재배포된다. 카탈로그와 함께 TTS·BGM 생성도 딸려
# 오는데, 둘 다 작가 본인의 동작이고 크레딧 판정은 라우트 안에 그대로 있다.
app.include_router(audio.router, prefix="/api/v1")

# 쇼츠 발행용 음성 — 위 라우터의 `/audio/tts`와 **다른 경로다.** 저쪽은 캐릭터 대사를
# 한 건씩 듣는 기능이라 코인을 받고, 이쪽은 브라우저가 굽는 쇼츠에 얹는 음성이라
# 받지 않는다(과금 = AI 호출 비용, 그리고 이 발행에는 영상 모델 호출이 없다).
app.include_router(reel_audio.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "healthy"}


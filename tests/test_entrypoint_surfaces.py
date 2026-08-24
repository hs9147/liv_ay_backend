"""배포 단위별 라우트 표면 — 무엇이 어디에 붙어 있는가.

다섯 엔트리포인트가 같은 코드베이스에서 조립되므로, 라우터 등록 한 줄이면 경계가 조용히
무너진다. 분산 체제 v1.0 §5로 나눈 이유(스케일·배포주기·의존성·격리)는 전부 "같은
프로세스에 있지 않다"에 걸려 있어서, 그 사실 자체를 검사한다.
"""
import pytest


def _paths(app) -> set[str]:
    app.openapi_schema = None
    return {p for p in app.openapi()["paths"] if not p.startswith("/test/")}


@pytest.fixture(scope="module")
def surfaces():
    from app.entrypoints.app_api import app as app_api
    from app.entrypoints.media_api import app as media_api
    from app.entrypoints.studio_api import app as studio_api
    from app.entrypoints.universe_api import app as universe_api
    from app.entrypoints.world_api import app as world_api

    return {
        "app": _paths(app_api),
        "media": _paths(media_api),
        "studio": _paths(studio_api),
        "universe": _paths(universe_api),
        "world": _paths(world_api),
    }


def test_universe_serves_the_published_boardgame_surface(surfaces):
    assert "/api/v1/boardgames" in surfaces["universe"]
    assert "/api/v1/boardgames/{game_id}" in surfaces["universe"]
    assert "/api/v1/boardgames/{game_id}/rating" in surfaces["universe"]
    assert "/api/v1/boardgames/{game_id}/versions/{version}" in surfaces["universe"]


def test_app_api_no_longer_carries_them(surfaces):
    # 상용 개시로 들어가는 단위다. universe 반복이 이 서비스를 다시 배포하게 만들면
    # 나눈 의미가 없다.
    assert not [p for p in surfaces["app"] if "boardgame" in p]


def test_publishing_stays_on_studio_api(surfaces):
    # 발행·공개 전환은 작가의 동작이고 Pro 게이트를 지난다. 플레이어가 보는 단위에
    # 그게 있으면 안 된다.
    assert "/api/v1/studio/boardgames/{game_id}/publish" in surfaces["studio"]
    assert "/api/v1/studio/boardgames/{game_id}/visibility" in surfaces["studio"]
    assert not [p for p in surfaces["universe"] if p.startswith("/api/v1/studio/")]


def test_the_wallet_did_not_follow_universe(surfaces):
    # 재화·결제는 app-api에 남는다. 지갑에 네트워크 경계를 넣는 순간 분산 트랜잭션이
    # 되고, 그건 분산 체제 검토서가 마이크로서비스를 기각한 이유다(§1.3).
    assert any(p.startswith("/api/v1/credit") for p in surfaces["app"])
    assert not [p for p in surfaces["universe"] if p.startswith("/api/v1/credit")]
    assert not [p for p in surfaces["universe"] if p.startswith("/api/v1/shop")]


def test_community_is_served_by_universe_and_nobody_else(surfaces):
    # app-api는 이미 /content/*로 자기 열람 표면을 갖고 있다. 여기 것을 거기 붙이면
    # 같은 스키마에 두 번째 표면이 생긴다 (결정 32).
    assert "/api/v1/community/authors/{author_uid}" in surfaces["universe"]
    assert "/api/v1/community/works/{content_id}" in surfaces["universe"]
    for name in ("app", "studio", "world"):
        assert not [p for p in surfaces[name] if p.startswith("/api/v1/community")], name


def test_the_audio_catalog_is_the_same_router_on_two_units(surfaces):
    """에디터가 BGM을 고르려면 카탈로그가 필요하다 — 사본이 아니라 같은 라우터다(결정 32).

    **app-api에는 없다.** media 표면은 전부 media-api로 갔다. 앱의 UGC 화면도 이제
    거기로 부른다(MEDIA_API_BASE_URL).
    """
    assert "/api/v1/audio/catalog" in surfaces["studio"]
    assert "/api/v1/audio/catalog" in surfaces["media"]
    # 플레이어가 보는 단위에는 저작 도구가 붙지 않는다.
    assert not [p for p in surfaces["universe"] if p.startswith("/api/v1/audio")]
    assert not [p for p in surfaces["world"] if p.startswith("/api/v1/audio")]


def test_ebook_reading_lives_only_on_universe(surfaces):
    """전자책 읽기·공개 전환 — universe에만. 읽는 앱이 universe라서 그 자리로 갔다."""
    assert "/api/v1/ebooks" in surfaces["universe"]
    assert "/api/v1/ebooks/{content_id}" in surfaces["universe"]
    assert "/api/v1/ebooks/me" in surfaces["universe"]
    for name in ("app", "studio", "world"):
        assert not [p for p in surfaces[name] if p.startswith("/api/v1/ebooks")], name


def test_ebook_publishing_stays_on_studio_api(surfaces):
    """발행은 저작 동작이라 Pro 게이트를 지난다 — 읽는 사람이 보는 universe엔 없다."""
    assert "/api/v1/studio/nodes/{node_id}/publish/ebook" in surfaces["studio"]
    assert not [p for p in surfaces["universe"] if "publish/ebook" in p]


def test_world_surface_stays_on_world_api(surfaces):
    # 호출자가 Unity 앱 하나뿐이고 배포 주기가 게임 클라이언트에 묶인다 —
    # 상용 개시로 들어가는 app-api를 세계 런타임 사정으로 다시 배포하게 만들면
    # 나눈 의미가 없다 (liv_ay_world ADR-019).
    assert "/api/v1/world/event-reports" in surfaces["world"]
    for name in ("app", "studio", "universe"):
        assert not [p for p in surfaces[name] if p.startswith("/api/v1/world")], name


def test_world_api_carries_nothing_else(surfaces):
    # 반대 방향도 막는다. world-api는 인증을 자체 검증하고 Firestore를 직접 읽는
    # 최소 단위다 — 재화·발행·보드게임 표면이 따라 들어오면 그 최소성이 깨진다.
    assert not [p for p in surfaces["world"] if not p.startswith(("/api/v1/world", "/health"))]


def test_every_unit_answers_health(surfaces):
    for name, paths in surfaces.items():
        assert "/health" in paths, name


def test_media_api_carries_the_stamping_surface(surfaces):
    # 표식 굽기는 한 건에 최대 211MB를 쓴다(실측). app-api는 512Mi에 동시 80이라
    # 두 건이 겹치면 그 인스턴스의 결제 요청까지 함께 죽는다 — 나눈 이유가 이것이다.
    assert "/api/v1/media/{media_id}/stamped" in surfaces["media"]


def test_the_wallet_did_not_follow_media(surfaces):
    # universe와 같은 판단이다. 지갑에 네트워크 경계를 넣지 않는다(§1.3).
    assert not [p for p in surfaces["media"] if p.startswith("/api/v1/credit")]
    assert not [p for p in surfaces["media"] if p.startswith("/api/v1/shop")]


def test_media_left_app_api(surfaces):
    """app-api에는 media 표면이 **하나도 없다** — 그래야 이미지에서 media 의존성을 던다.

    한 줄이라도 남으면 라우터가 모듈 수준에서 media 서비스를 import하고,
    `requirements/media.txt`가 app-api 이미지에 다시 따라 들어온다. 그때 실패하는
    것은 배포가 아니라 **부팅**이라 조용하지는 않지만, 여기서 먼저 잡는다.
    """
    leftover = [
        p for p in surfaces["app"]
        if p.startswith(("/api/v1/media", "/api/v1/image", "/api/v1/audio"))
        or "/generate/" in p
    ]
    assert not leftover, f"app-api에 남은 media 표면: {leftover}"

"""⑤ universe-api의 어느 라우트가 로그인 없이 열리는가 — 열거 안전망.

universe-api는 이제 **섞인 표면**이다. 열람은 비로그인으로 열리고(총괄 확정 2026-08 —
같은 `contents_public`을 읽는 app-api `/content/list`가 비로그인 열람이라 여기만 막으면
한 스키마에 인증 태도가 둘이 된다), 평가와 패키지 수신은 인증이다.

섞인 표면의 위험은 라우터에 한 줄 더하는 것으로 조용히 열리는 것이다. 그래서 열린
라우트를 여기 **적어 두고** 대조한다 — 새 라우트를 열려면 이 표를 고쳐야 하고, 그건
지나가다 하는 일이 아니다. studio(NFR-8)·world가 쓰는 것과 같은 형태의 안전망이다.
"""
from fastapi.routing import APIRoute

from app.core.dependencies import get_current_user
from app.entrypoints.universe_api import app

# 로그인 없이 읽히는 것. 전부 "공개로 전환된 것만 나오고 신원이 답을 바꾸지 않는" 표면이다.
OPEN = {
    ("GET", "/health"),
    ("GET", "/api/v1/boardgames"),
    # 규칙은 **게임을 열기 전에** 읽는 것이다. 목록이 비로그인으로 열리는데 무슨
    # 게임인지 알아보려고 로그인해야 하면 목록을 연 이유가 사라진다. 패키지 수신
    # (GET /boardgames/{id})은 여전히 인증이다 — 그건 실행이고, 주인 판정에 uid를 쓴다.
    ("GET", "/api/v1/boardgames/{game_id}/rules"),
    ("GET", "/api/v1/community/authors/{author_uid}"),
    ("GET", "/api/v1/community/works"),
    ("GET", "/api/v1/community/works/{content_id}"),
    ("GET", "/api/v1/ebooks"),
    ("GET", "/api/v1/ebooks/{content_id}"),
    # 웹툰·쇼츠도 전자책과 같은 서가다. 셋에 인증 태도가 갈리면 같은 화면에서
    # 어떤 칸은 열리고 어떤 칸은 로그인을 요구하게 된다.
    ("GET", "/api/v1/comics"),
    ("GET", "/api/v1/comics/{content_id}"),
    ("GET", "/api/v1/reels"),
    ("GET", "/api/v1/reels/{content_id}"),
    # 덧글 **읽기**는 페이지의 일부다. 페이지가 비로그인으로 열리는데 그 안의 덧글만
    # 로그인을 요구하면 한 화면에 인증 태도가 둘이 된다. 쓰기·지우기·설정은 아래처럼
    # 전부 인증이다 — 신원이 거기서 규칙의 일부가 된다.
    ("GET", "/api/v1/community/authors/{author_uid}/comments"),
    ("GET", "/api/v1/community/works/{content_id}/comments"),
}


def _routes():
    return [(m, r.path, r)
            for r in app.routes if isinstance(r, APIRoute)
            for m in sorted(r.methods) if m != "HEAD"]


def _is_gated(route: APIRoute) -> bool:
    return get_current_user in {d.call for d in route.dependant.dependencies}


def test_nothing_opened_without_saying_so():
    opened = {(m, p) for m, p, r in _routes() if not _is_gated(r)}
    assert opened == OPEN, f"열린 라우트가 표와 다르다: 표에 없는 것 {opened - OPEN}, 표에만 있는 것 {OPEN - opened}"


def test_writing_a_comment_stays_gated():
    # 누가 썼는지 남지 않으면 지울 사람도 정할 수 없고, 작가가 켠 것은 덧글이 아니라
    # 익명 게시판이 된다.
    gated = {(m, p) for m, p, r in _routes() if _is_gated(r)}
    assert ("POST", "/api/v1/community/authors/{author_uid}/comments") in gated
    assert ("POST", "/api/v1/community/works/{content_id}/comments") in gated
    assert ("DELETE", "/api/v1/community/comments/{comment_id}") in gated
    # 켜고 끄는 것은 그 계정의 주인만 한다.
    assert ("GET", "/api/v1/community/me/comment-settings") in gated
    assert ("PUT", "/api/v1/community/me/comment-settings") in gated


def test_visibility_and_my_works_stay_gated():
    """공개 전환은 그 작품의 작가만 한다 — 신원이 규칙의 일부다.

    **세 발행물 모두** 본다. 하나만 검사하면 나머지 둘이 열려도 통과한다."""
    gated = {(m, p) for m, p, r in _routes() if _is_gated(r)}
    for kind in ("ebooks", "comics", "reels"):
        assert ("GET", f"/api/v1/{kind}/me") in gated, kind
        assert ("PATCH", "/api/v1/%s/{content_id}/visibility" % kind) in gated, kind


def test_rating_and_package_fetch_stay_gated():
    # 신원이 규칙의 일부인 것들. 평가는 한 사람당 한 번(작가 제외), 패키지는 주인 판정에
    # uid를 쓴다 — 이 둘이 열리면 규칙이 성립하지 않는다.
    gated = {(m, p) for m, p, r in _routes() if _is_gated(r)}
    assert ("PUT", "/api/v1/boardgames/{game_id}/rating") in gated
    assert ("GET", "/api/v1/boardgames/{game_id}/rating") in gated
    assert ("GET", "/api/v1/boardgames/{game_id}") in gated

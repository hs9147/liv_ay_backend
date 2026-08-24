"""community 열람을 HTTP로 두들긴다 — 서비스 단위 검사가 못 보는 자리들.

여기서만 잡히는 것이 셋이다:

1. **`AppError`가 404로 나가는가.** 라우트는 `except ValueError`로 잡는다. `AppError`가
   `ValueError`를 상속하는 것에 기대고 있어서, 그 상속이 끊기면 비공개 작품 요청이
   404가 아니라 500이 된다 — 서비스 검사는 예외만 보므로 이 변화를 못 본다.
2. **비로그인 열람.** 라우트에 게이트가 붙었는지는 라우트 밖에서만 보인다. 어느 표면이
   열려 있는지의 표는 `test_universe_surface_auth`가 지키고, 여기서는 토큰 없는 요청이
   실제로 내용을 받는지를 본다.
3. **응답 키.** universe 앱의 Dart 모델이 읽는 이름과 서버가 내보내는 이름이 같은지.
   이 저장소에서 그 계약을 확인할 수 있는 유일한 자리다(Flutter 툴체인이 없다).
"""
import pytest
from fastapi.testclient import TestClient

from app.entrypoints.universe_api import app
from tests.test_community_service import FakeDb, _register

client = TestClient(app)


@pytest.fixture
def db(mocker):
    fake = FakeDb()
    mocker.patch("app.domains.content.routes.community.get_db", return_value=fake)
    return fake


def test_work_page_sends_the_keys_the_app_reads(db):
    # universe의 `CommunityWork.fromJson`·`WorkPage.fromJson`이 읽는 이름들.
    _register(db, "c1")
    body = client.get("/api/v1/community/works/c1").json()

    for key in ("content_id", "title", "synopsis", "thumbnail_url", "author_uid",
                "author_nickname", "avg_rating", "rating_count", "origin",
                "era", "background_description"):
        assert key in body, key


def test_author_page_sends_the_keys_the_app_reads(db):
    _register(db, "c1", "author1")
    body = client.get("/api/v1/community/authors/author1").json()

    assert body["author_uid"] == "author1"
    assert body["nickname"] == "달빛작가"
    assert body["work_count"] == 1
    assert body["works"][0]["content_id"] == "c1"


def test_the_game_payload_does_not_go_over_the_wire(db):
    _register(db, "c1")
    body = client.get("/api/v1/community/works/c1").json()

    for leaked in ("context", "characters", "events", "max_players", "game_mode"):
        assert leaked not in body, leaked


def test_a_work_that_is_not_browsable_answers_404(db):
    # 500이 아니라 404여야 한다. `AppError`가 `ValueError`이기 때문에 성립하는 경로다.
    _register(db, "c1", is_registered=False)
    res = client.get("/api/v1/community/works/c1")

    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "CONTENT_NOT_FOUND"


def test_community_reads_without_signing_in(db):
    """로그인 없이 읽힌다 (총괄 확정 2026-08).

    앞선 리비전은 여기에 인증을 요구했다. 같은 `contents_public`을 읽는 app-api
    `/content/list`는 비로그인 열람이므로, 한 스키마에 인증 태도가 둘이었다 —
    `is_registered` 건과 같은 종류의 어긋남이고, 그 상태에서는 로그인이 없는 universe
    앱이 아무 화면도 못 읽었다.

    무엇이 열렸는지는 `test_universe_surface_auth`가 표로 지킨다. 여기서 확인하는 것은
    토큰 없는 요청이 **실제로 내용을 받는다**는 것이다.
    """
    _register(db, "c1", "author1")

    work = client.get("/api/v1/community/works/c1")
    assert work.status_code == 200
    assert work.json()["title"] == "달빛 아래"

    authors = client.get("/api/v1/community/authors/author1")
    assert authors.status_code == 200
    assert authors.json()["work_count"] == 1


# ── 덧글 HTTP ────────────────────────────────────────────────
#
# 여기서만 잡히는 것: **상태 코드**. 작가가 닫아 둔 표면에 쓰는 것은 잘못된 입력이
# 아니라 거절이라 403이어야 하고, 400으로 나가면 앱은 "입력이 틀렸다"로 그린다.

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.domains.content.services.comment_service import CommentService

READER = "reader1"


@pytest.fixture
def signed_in():
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        uid=READER, email="r@r.co")
    yield
    app.dependency_overrides.clear()


def test_reading_comments_needs_no_login(db):
    CommentService(db).set_settings("author1", author_page=True, work_pages=False)
    body = client.get("/api/v1/community/authors/author1/comments").json()

    assert body == {"enabled": True, "comments": []}


def test_a_closed_surface_answers_enabled_false_not_an_error(db):
    # 앱이 이 값으로 입력칸을 그릴지 정한다. 404였다면 작가 페이지가 없는 것처럼 보인다.
    res = client.get("/api/v1/community/authors/author1/comments")
    assert res.status_code == 200
    assert res.json()["enabled"] is False


def test_writing_to_a_closed_surface_is_403_not_400(db, signed_in):
    _register(db, "c1", "author1")
    res = client.post("/api/v1/community/works/c1/comments", json={"body": "재밌어요"})

    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "COMMENTS_DISABLED"


def test_the_round_trip_the_app_makes(db, signed_in):
    _register(db, "c1", "author1")
    CommentService(db).set_settings("author1", author_page=False, work_pages=True)

    posted = client.post("/api/v1/community/works/c1/comments", json={"body": "재밌어요"})
    assert posted.status_code == 201
    # universe의 `Comment.fromJson`이 읽는 이름들.
    for key in ("comment_id", "author_uid", "author_nickname", "body", "created_at"):
        assert key in posted.json(), key

    listing = client.get("/api/v1/community/works/c1/comments").json()
    assert [c["body"] for c in listing["comments"]] == ["재밌어요"]

    gone = client.delete(f"/api/v1/community/comments/{posted.json()['comment_id']}")
    assert gone.status_code == 200
    assert client.get("/api/v1/community/works/c1/comments").json()["comments"] == []


def test_deleting_someone_elses_comment_is_403(db, signed_in):
    CommentService(db).set_settings("author1", author_page=True, work_pages=False)
    mine = CommentService(db).add_comment("other", "author", "author1", "남의 덧글")

    res = client.delete(f"/api/v1/community/comments/{mine['comment_id']}")
    assert res.status_code == 403


def test_an_unreadable_work_has_no_comment_surface(db, signed_in):
    # 페이지가 404인데 덧글만 200이면 그 404는 비공개가 아니다.
    _register(db, "hidden", "author1", is_registered=False)
    assert client.get("/api/v1/community/works/hidden/comments").status_code == 404
    assert client.post("/api/v1/community/works/hidden/comments",
                       json={"body": "여기 있나요?"}).status_code == 404


def test_settings_round_trip(db, signed_in):
    assert client.get("/api/v1/community/me/comment-settings").json() == {
        "author_page": False, "work_pages": False}

    put = client.put("/api/v1/community/me/comment-settings",
                     json={"author_page": True, "work_pages": False})
    assert put.json() == {"author_page": True, "work_pages": False}
    assert client.get("/api/v1/community/me/comment-settings").json()["author_page"] is True


def test_an_empty_comment_never_reaches_the_service(db, signed_in):
    # 모델이 먼저 막는다(422). 서비스의 COMMENT_EMPTY는 그 뒤의 그물이다.
    CommentService(db).set_settings("author1", author_page=True, work_pages=False)
    assert client.post("/api/v1/community/authors/author1/comments",
                       json={"body": ""}).status_code == 422


def test_browse_works_needs_no_login(db):
    _register(db, "c1", "author1")
    body = client.get("/api/v1/community/works").json()
    assert [w["content_id"] for w in body] == ["c1"]


def test_browse_route_does_not_collide_with_the_single_work_route(db):
    # 세그먼트 수가 달라 겹치지 않는다 — content_id="works"인 작품을 찾지 않는다.
    _register(db, "c1", "author1")
    assert client.get("/api/v1/community/works").status_code == 200
    assert client.get("/api/v1/community/works/c1").status_code == 200

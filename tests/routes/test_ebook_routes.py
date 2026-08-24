"""전자책 열람·공개 라우트를 HTTP로 두들긴다.

여기서만 잡히는 것: 상태 코드(`AppError`→404/403 변환), 비로그인 열람, `/me`가
`/{content_id}`에 먹히지 않는지, universe의 Dart 모델이 읽는 키.
"""
import pytest
from fastapi.testclient import TestClient

from app.core.dependencies import AuthenticatedUser, get_current_user
from app.domains.content.services.ebook_service import EbookService
from app.entrypoints.universe_api import app

client = TestClient(app)

AUTHOR = "author1"


@pytest.fixture
def db(mocker):
    from tests.test_community_service import FakeDb
    fake = FakeDb()
    mocker.patch("app.domains.content.routes.ebooks.get_db", return_value=fake)
    return fake


@pytest.fixture
def signed_in():
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        uid=AUTHOR, email="a@a.co")
    yield
    app.dependency_overrides.clear()


def _publish(db, title="달빛 아래"):
    return EbookService(db).publish(
        AUTHOR, None, title, "어느 밤", False,
        [{"title": "1장", "text": "본문"}], "nd_work1", 1, 1,
        {"images": False, "text_ai_assisted": False})


def test_browse_needs_no_login(db):
    cid = _publish(db)
    EbookService(db).set_public(AUTHOR, cid, True)

    body = client.get("/api/v1/ebooks").json()
    assert [b["content_id"] for b in body] == [cid]


def test_a_private_book_is_404_not_403(db):
    cid = _publish(db)
    res = client.get(f"/api/v1/ebooks/{cid}")
    assert res.status_code == 404


def test_reading_sends_the_keys_the_app_needs(db):
    cid = _publish(db)
    EbookService(db).set_public(AUTHOR, cid, True)

    body = client.get(f"/api/v1/ebooks/{cid}").json()
    for key in ("content_id", "title", "synopsis", "author_uid", "author_nickname", "chapters"):
        assert key in body, key
    assert body["chapters"] == [{"title": "1장", "text": "본문"}]


def test_me_is_not_swallowed_by_the_content_id_route(db, signed_in):
    """`/ebooks/me`가 `/ebooks/{content_id}` 라우트로 먹히지 않는가.

    먹히면 서버는 content_id="me"인 책을 찾다가 EBOOK_NOT_FOUND(404)를 낸다 — 라우트가
    없는 것도 게이트에 막힌 것도 아니라서, 이 HTTP 검사 없이는 안 보인다.
    """
    res = client.get("/api/v1/ebooks/me")
    assert res.status_code == 200
    assert res.json() == []


def test_my_books_needs_login(db):
    # Authorization 헤더 자체가 없으면 라우트 본문에 닿기도 전에 FastAPI가 422로 끊는다
    # (`get_current_user`가 그 헤더를 필수로 받는다) — 토큰이 있는데 틀린 경우만 401이다.
    res = client.get("/api/v1/ebooks/me")
    assert res.status_code == 422


def test_the_full_publish_to_visibility_round_trip(db, signed_in):
    cid = _publish(db, title="공개 전")

    # universe에서 켠다.
    flipped = client.patch(f"/api/v1/ebooks/{cid}/visibility", json={"is_public": True})
    assert flipped.status_code == 200
    assert flipped.json() == {"content_id": cid, "is_public": True}

    assert [b["content_id"] for b in client.get("/api/v1/ebooks").json()] == [cid]
    assert client.get(f"/api/v1/ebooks/{cid}").status_code == 200


def test_a_stranger_cannot_flip_someone_elses_book(db):
    cid = _publish(db)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        uid="stranger1", email="s@s.co")
    try:
        res = client.patch(f"/api/v1/ebooks/{cid}/visibility", json={"is_public": True})
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 403

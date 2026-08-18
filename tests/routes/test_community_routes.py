"""community 열람을 HTTP로 두들긴다 — 서비스 단위 검사가 못 보는 자리들.

여기서만 잡히는 것이 셋이다:

1. **`AppError`가 404로 나가는가.** 라우트는 `except ValueError`로 잡는다. `AppError`가
   `ValueError`를 상속하는 것에 기대고 있어서, 그 상속이 끊기면 비공개 작품 요청이
   404가 아니라 500이 된다 — 서비스 검사는 예외만 보므로 이 변화를 못 본다.
2. **인증 게이트.** 라우트가 `get_current_user`를 물고 있는지는 라우트 밖에서만 보인다.
3. **응답 키.** universe 앱의 Dart 모델이 읽는 이름과 서버가 내보내는 이름이 같은지.
   이 저장소에서 그 계약을 확인할 수 있는 유일한 자리다(Flutter 툴체인이 없다).
"""
import pytest
from fastapi.testclient import TestClient

from app.core.dependencies import get_current_user
from app.entrypoints.universe_api import app
from tests.test_community_service import FakeDb, _register

client = TestClient(app)


class DummyUser:
    uid = "reader1"


@pytest.fixture
def db(mocker):
    fake = FakeDb()
    mocker.patch("app.domains.content.routes.community.get_db", return_value=fake)
    return fake


@pytest.fixture
def signed_in():
    app.dependency_overrides[get_current_user] = lambda: DummyUser()
    yield
    app.dependency_overrides.clear()


def test_work_page_sends_the_keys_the_app_reads(db, signed_in):
    # universe의 `CommunityWork.fromJson`·`WorkPage.fromJson`이 읽는 이름들.
    _register(db, "c1")
    body = client.get("/api/v1/community/works/c1").json()

    for key in ("content_id", "title", "synopsis", "thumbnail_url", "author_uid",
                "author_nickname", "avg_rating", "rating_count", "origin",
                "era", "background_description"):
        assert key in body, key


def test_author_page_sends_the_keys_the_app_reads(db, signed_in):
    _register(db, "c1", "author1")
    body = client.get("/api/v1/community/authors/author1").json()

    assert body["author_uid"] == "author1"
    assert body["nickname"] == "달빛작가"
    assert body["work_count"] == 1
    assert body["works"][0]["content_id"] == "c1"


def test_the_game_payload_does_not_go_over_the_wire(db, signed_in):
    _register(db, "c1")
    body = client.get("/api/v1/community/works/c1").json()

    for leaked in ("context", "characters", "events", "max_players", "game_mode"):
        assert leaked not in body, leaked


def test_a_work_that_is_not_browsable_answers_404(db, signed_in):
    # 500이 아니라 404여야 한다. `AppError`가 `ValueError`이기 때문에 성립하는 경로다.
    _register(db, "c1", is_registered=False)
    res = client.get("/api/v1/community/works/c1")

    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "CONTENT_NOT_FOUND"


def test_reading_community_requires_signing_in(db):
    """열람 표면이라도 게이트는 있다 — 로그인 없이는 작품이 나오지 않는다.

    헤더가 아예 없으면 422다(플랫폼 공통 — `get_current_user`의 `Header(...)`가
    필수 파라미터라 FastAPI 검증에서 걸린다). 형식이 틀린 헤더는 401이다. 여기서
    확인하는 것은 코드 번호가 아니라 **어느 쪽도 200이 아니고 본문이 새지 않는다**는
    것이다 — 번호를 바꾸려면 플랫폼 전체를 함께 고쳐야 한다.
    """
    _register(db, "c1")

    for res in (client.get("/api/v1/community/works/c1"),
                client.get("/api/v1/community/authors/author1")):
        assert res.status_code == 422
        assert "달빛 아래" not in res.text

    bad = client.get("/api/v1/community/works/c1",
                     headers={"Authorization": "not-a-bearer-token"})
    assert bad.status_code == 401

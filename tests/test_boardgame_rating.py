"""BoardgameRatingService — 공개 게임 평가.

자동 평가와 반대편이다: 자동 평가는 작가만 보고 서버에 오지도 않는 반면, 여기 있는
숫자는 공개된다. 그래서 검사도 "누가 못 매기는가"에 몰려 있다 — 비공개 게임과 작가
자신이다.
"""
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.boardgame_rating_service import (
    MIN_PUBLIC_RATINGS,
    BoardgameRatingService,
    aggregate_of,
)
from tests.test_studio_boardgame_publish import FakeDb


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def svc(db):
    return BoardgameRatingService(db)


def _game(db, *, visibility="public", owner="author", game_id="bg_1"):
    db.collections.setdefault("studio_boardgames", {})[game_id] = {
        "game_id": game_id,
        "owner_uid": owner,
        "name": "게임",
        "visibility": visibility,
        "published_version": 1,
        "published_at": datetime.now(timezone.utc),
    }
    return game_id


def _scores(fun=5, function=4, difficulty=3):
    return {"fun": fun, "function": function, "difficulty": difficulty}


def _rate_many(svc, game_id, funs):
    for i, fun in enumerate(funs):
        svc.rate(f"player{i}", game_id, _scores(fun=fun))


def test_ratings_average_across_people_once_enough_have_rated(db, svc):
    game_id = _game(db)
    _rate_many(svc, game_id, [5] * (MIN_PUBLIC_RATINGS - 1) + [1])

    read = svc.read("outsider", game_id)
    assert read["aggregate"]["count"] == MIN_PUBLIC_RATINGS
    assert read["aggregate"]["fun"] == round((5 * (MIN_PUBLIC_RATINGS - 1) + 1) / MIN_PUBLIC_RATINGS, 1)
    assert read["aggregate"]["function"] == 4.0
    assert read["mine"] is None                       # outsider는 아직 안 매겼다


def test_averages_stay_hidden_until_enough_people_have_rated(db, svc):
    # 한두 명이 매긴 4.8은 그 게임에 대해 아무것도 말해주지 않으면서 숫자처럼 보인다.
    game_id = _game(db)
    _rate_many(svc, game_id, [5] * (MIN_PUBLIC_RATINGS - 1))

    aggregate = svc.read("outsider", game_id)["aggregate"]
    assert aggregate["count"] == MIN_PUBLIC_RATINGS - 1     # 인원수는 점수가 아니다
    assert aggregate["min_count"] == MIN_PUBLIC_RATINGS     # 기준선을 앱이 베끼지 않게
    assert aggregate["fun"] is None
    assert aggregate["function"] is None
    assert aggregate["difficulty"] is None


def test_a_rater_still_sees_their_own_rating_below_the_threshold(db, svc):
    # 감추는 것은 평균이지 자기가 매긴 값이 아니다.
    game_id = _game(db)
    svc.rate("player1", game_id, _scores(fun=2))

    read = svc.read("player1", game_id)
    assert read["aggregate"]["fun"] is None
    assert read["mine"]["fun"] == 2


def test_changing_a_rating_replaces_it_rather_than_adding_one(db, svc):
    game_id = _game(db)
    _rate_many(svc, game_id, [5] * MIN_PUBLIC_RATINGS)
    svc.rate("player0", game_id, _scores(fun=1))       # 이미 매긴 사람이 고쳐 쓴다

    read = svc.read("player0", game_id)
    assert read["aggregate"]["count"] == MIN_PUBLIC_RATINGS
    assert read["aggregate"]["fun"] == round((5 * (MIN_PUBLIC_RATINGS - 1) + 1) / MIN_PUBLIC_RATINGS, 1)
    assert read["mine"]["fun"] == 1


def test_a_private_game_cannot_be_rated(db, svc):
    # 아무도 못 받아 본 게임이다. 존재도 알려주지 않는다.
    game_id = _game(db, visibility="private")
    with pytest.raises(AppError) as e:
        svc.rate("player1", game_id, _scores())
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"

    with pytest.raises(AppError):
        svc.read("player1", game_id)


def test_the_author_cannot_rate_their_own_game(db, svc):
    # 자기 평점을 자기가 올릴 수 있으면 공개 평점이 아무 뜻도 없어진다.
    game_id = _game(db, owner="author")
    with pytest.raises(AppPermissionError) as e:
        svc.rate("author", game_id, _scores())
    assert e.value.code == "BOARDGAME_RATING_SELF"


def test_missing_game(svc):
    with pytest.raises(AppError) as e:
        svc.rate("player1", "bg_missing", _scores())
    assert e.value.code == "STUDIO_BOARDGAME_NOT_FOUND"


def test_no_ratings_yet_reads_as_empty_not_as_zero():
    # 0점과 "아직 아무도 안 매김"은 다르다. 평균을 0으로 내보내면 새 게임이 최악점으로 뜬다.
    assert aggregate_of({}) == {
        "count": 0,
        "min_count": MIN_PUBLIC_RATINGS,
        "fun": None,
        "function": None,
        "difficulty": None,
    }

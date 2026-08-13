"""StudioBoardgameService 단위 테스트 — 인메모리 Firestore 페이크.

서버는 definition을 불투명하게 다룬다: 깨진 초안도 저장된다(린트는 에디터·실행은
런타임 Loader 소관). 서버가 지키는 것만 검증한다 — 소유권, 조건부 쓰기 충돌(409),
개수·크기 상한, 목록의 경량성(definition 미포함).
"""
from datetime import timedelta

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.boardgame_service import (
    MAX_DEFINITION_BYTES,
    MAX_GAMES_PER_USER,
    StudioBoardgameService,
)
from app.models.studio import (
    StudioBoardgameCreateRequest,
    StudioBoardgameUpdateRequest,
)


class FakeSnapshot:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data else None


class FakeDocRef:
    def __init__(self, coll, doc_id):
        self._coll, self._id = coll, doc_id

    def get(self):
        return FakeSnapshot(self._coll.docs.get(self._id))

    def set(self, data):
        self._coll.docs[self._id] = dict(data)

    def update(self, updates):
        self._coll.docs[self._id].update(updates)

    def delete(self):
        self._coll.docs.pop(self._id, None)


class FakeQuery:
    def __init__(self, docs):
        self._docs = docs

    def stream(self):
        return [FakeSnapshot(d) for d in self._docs]


class FakeCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}

    def document(self, doc_id):
        return FakeDocRef(self, doc_id)

    def where(self, filter):
        return FakeQuery([d for d in self.docs.values() if d.get(filter.field_path) == filter.value])


class FakeDb:
    def __init__(self):
        self._coll = FakeCollection()

    def collection(self, name):
        assert name == "studio_boardgames"
        return self._coll


@pytest.fixture
def svc():
    return StudioBoardgameService(FakeDb())


def _create(svc, uid="u1", name="장기 초안", definition=None):
    return svc.create_game(uid, StudioBoardgameCreateRequest(name=name, definition=definition or {"id": "draft"}))


def test_create_and_get_roundtrip(svc):
    game = _create(svc, definition={"id": "janggi", "players": ["a"]})
    got = svc.get_game("u1", game["game_id"])
    assert got["name"] == "장기 초안"
    assert got["definition"] == {"id": "janggi", "players": ["a"]}
    assert got["created_at"] == got["updated_at"]


def test_broken_draft_is_saved_verbatim(svc):
    # 서버는 definition을 검증하지 않는다 — 깨진 초안이 저장되는 것이 사양이다.
    game = _create(svc, definition={"moves": "not-an-array", "junk": 1})
    assert svc.get_game("u1", game["game_id"])["definition"]["moves"] == "not-an-array"


def test_list_is_light_and_sorted_by_recency(svc):
    a = _create(svc, name="A")
    b = _create(svc, name="B")
    svc.update_game("u1", a["game_id"], StudioBoardgameUpdateRequest(
        base_updated_at=a["updated_at"], name="A2"))
    games = svc.list_games("u1")
    assert [g["name"] for g in games] == ["A2", "B"]
    assert all("definition" not in g for g in games)


def test_owner_scope(svc):
    game = _create(svc, uid="u1")
    with pytest.raises(AppPermissionError):
        svc.get_game("u2", game["game_id"])
    assert svc.list_games("u2") == []


def test_missing_game_404(svc):
    with pytest.raises(AppError) as e:
        svc.get_game("u1", "bg_missing")
    assert e.value.code == "STUDIO_BOARDGAME_NOT_FOUND"


def test_conditional_write_conflict(svc):
    game = _create(svc)
    first = svc.update_game("u1", game["game_id"], StudioBoardgameUpdateRequest(
        base_updated_at=game["updated_at"], definition={"id": "v2"}))
    # 낡은 base_updated_at로 다시 쓰면 409 충돌 — 다른 탭의 저장을 덮지 않는다.
    with pytest.raises(AppError) as e:
        svc.update_game("u1", game["game_id"], StudioBoardgameUpdateRequest(
            base_updated_at=game["updated_at"] - timedelta(seconds=5), definition={"id": "v3"}))
    assert e.value.code == "STUDIO_BOARDGAME_CONFLICT"
    assert svc.get_game("u1", game["game_id"])["definition"] == {"id": "v2"}
    assert first["updated_at"] >= game["updated_at"]


def test_game_limit(svc):
    for i in range(MAX_GAMES_PER_USER):
        _create(svc, name=f"g{i}")
    with pytest.raises(AppError) as e:
        _create(svc, name="over")
    assert e.value.code == "STUDIO_BOARDGAME_LIMIT"


def test_definition_size_cap(svc):
    huge = {"blob": "x" * (MAX_DEFINITION_BYTES + 1)}
    with pytest.raises(AppError) as e:
        _create(svc, definition=huge)
    assert e.value.code == "STUDIO_BOARDGAME_TOO_LARGE"


def test_delete(svc):
    game = _create(svc)
    svc.delete_game("u1", game["game_id"])
    with pytest.raises(AppError):
        svc.get_game("u1", game["game_id"])

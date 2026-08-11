"""BoardgamePublishService — 발행 게이트와 불변 버전.

초안 저장소와 반대로 발행은 **검증한다**. 그 게이트가 실제 계약과 같은 판정을 내리는지
확인하는 유일한 방법은 계약의 픽스처를 그대로 통과시켜 보는 것이다 — 손으로 쓴
정의로는 "내가 상상한 스키마"만 검증된다.
"""
import json
import pathlib
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.contract import CONTRACT_VERSION
from app.domains.studio.services.boardgame_publish_service import (
    BoardgamePublishService,
    schema_faults,
)

FIXTURES = pathlib.Path(__file__).resolve().parents[2] / "liv_ay_contract" / "fixtures"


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
        return FakeSnapshot(self._coll.get(self._id))

    def set(self, data):
        self._coll[self._id] = json.loads(json.dumps(data, default=str))

    def update(self, updates):
        self._coll[self._id].update(updates)


class FakeDb:
    def __init__(self):
        self.collections: dict[str, dict] = {}

    def collection(self, name):
        return _FakeCollection(self.collections.setdefault(name, {}))


class _FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def document(self, doc_id):
        return FakeDocRef(self.docs, doc_id)


def _valid_definition():
    return json.loads((FIXTURES / "tic-tac-toe" / "definition.json").read_text(encoding="utf-8"))


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def svc(db):
    return BoardgamePublishService(db)


def _draft(db, definition, uid="u1", game_id="bg_1", name="게임"):
    db.collections.setdefault("studio_boardgames", {})[game_id] = {
        "game_id": game_id,
        "owner_uid": uid,
        "name": name,
        "definition": definition,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    return game_id


# ── 게이트가 계약과 같은 판정을 내리는가 ────────────────────────────

@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_every_contract_fixture_passes_the_publish_gate():
    manifest = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
    checked = 0
    for entry in manifest["fixtures"]:
        definition = json.loads((FIXTURES / entry["definition"]).read_text(encoding="utf-8"))
        assert schema_faults(definition) == [], entry["id"]
        checked += 1
    assert checked >= 50, f"픽스처가 {checked}개뿐 — 계약 체크아웃을 의심하라"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_gate_rejects_a_definition_the_contract_would_reject():
    # 음성 대조: 전부 통과한다는 결과가 검증이 실제로 도는 것을 의미해야 한다.
    definition = _valid_definition()
    definition["players"] = "not-an-array"
    faults = schema_faults(definition)
    assert faults and faults[0]["path"] == "/players"


def test_faults_are_capped():
    assert schema_faults({}) != []
    assert len(schema_faults({"id": 1, "players": 2, "turn": 3})) <= 20


# ── 발행 ────────────────────────────────────────────────────────

@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_publish_freezes_the_definition(db, svc):
    game_id = _draft(db, _valid_definition())
    package = svc.publish("u1", game_id)
    assert package["version"] == 1
    assert package["contract_version"] == CONTRACT_VERSION

    # 초안을 계속 고쳐도 발행된 버전은 움직이지 않는다 — 이게 발행의 전부다.
    db.collections["studio_boardgames"][game_id]["definition"]["id"] = "edited-after-publish"
    assert svc.get_package(game_id, 1)["definition"]["id"] != "edited-after-publish"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_republish_adds_a_version_and_keeps_the_old_one(db, svc):
    game_id = _draft(db, _valid_definition())
    svc.publish("u1", game_id)

    second = _valid_definition()
    second["id"] = "v2"
    db.collections["studio_boardgames"][game_id]["definition"] = second
    assert svc.publish("u1", game_id)["version"] == 2

    assert svc.get_package(game_id)["definition"]["id"] == "v2"          # 최신
    assert svc.get_package(game_id, 1)["definition"]["id"] != "v2"       # 옛 버전 그대로


def test_broken_draft_cannot_be_published(db, svc):
    game_id = _draft(db, {"moves": "not-an-array", "junk": 1})
    with pytest.raises(AppError) as e:
        svc.publish("u1", game_id)
    assert e.value.code == "STUDIO_BOARDGAME_INVALID"
    assert e.value.params["faults"]


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_only_the_owner_publishes(db, svc):
    game_id = _draft(db, _valid_definition(), uid="u1")
    with pytest.raises(AppPermissionError):
        svc.publish("u2", game_id)


def test_missing_game(svc):
    with pytest.raises(AppError) as e:
        svc.publish("u1", "bg_missing")
    assert e.value.code == "STUDIO_BOARDGAME_NOT_FOUND"


def test_unpublished_game_has_no_package(db, svc):
    game_id = _draft(db, {"id": "draft"})
    with pytest.raises(AppError) as e:
        svc.get_package(game_id)
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"


def test_unknown_version(db, svc):
    game_id = _draft(db, {"id": "draft"})
    with pytest.raises(AppError) as e:
        svc.get_package(game_id, 7)
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"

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


class _FakeQuery:
    def __init__(self, docs):
        self._docs = docs

    def stream(self):
        return [FakeSnapshot(d) for d in self._docs]


class _FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def document(self, doc_id):
        return FakeDocRef(self.docs, doc_id)

    def where(self, filter):
        return _FakeQuery([d for d in self.docs.values() if d.get(filter.field_path) == filter.value])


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
    assert svc.get_package(game_id, "u1", 1)["definition"]["id"] != "edited-after-publish"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_republish_adds_a_version_and_keeps_the_old_one(db, svc):
    game_id = _draft(db, _valid_definition())
    svc.publish("u1", game_id)

    second = _valid_definition()
    second["id"] = "v2"
    db.collections["studio_boardgames"][game_id]["definition"] = second
    assert svc.publish("u1", game_id)["version"] == 2

    assert svc.get_package(game_id, "u1")["definition"]["id"] == "v2"        # 최신
    assert svc.get_package(game_id, "u1", 1)["definition"]["id"] != "v2"     # 옛 버전 그대로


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
        svc.get_package(game_id, "u1")
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"


def test_unknown_version(db, svc):
    game_id = _draft(db, {"id": "draft"})
    with pytest.raises(AppError) as e:
        svc.get_package(game_id, "u1", 7)
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"


# ── 공개 전환 ────────────────────────────────────────────────────

@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_publishing_does_not_make_a_game_public(db, svc):
    # 발행은 판을 굳히는 일이지 내보내는 일이 아니다. 작업은 비공개가 기본이다.
    game_id = _draft(db, _valid_definition())
    svc.publish("u1", game_id)
    assert svc.list_public() == []
    with pytest.raises(AppError) as e:
        svc.get_package(game_id, "someone-else")
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_going_public_puts_it_in_the_games_section(db, svc):
    game_id = _draft(db, _valid_definition(), name="공개할 게임")
    svc.publish("u1", game_id)
    svc.set_visibility("u1", game_id, "public")

    listed = svc.list_public()
    assert [g["game_id"] for g in listed] == [game_id]
    assert listed[0]["name"] == "공개할 게임"
    assert listed[0]["version"] == 1
    assert "definition" not in listed[0]          # 목록은 가볍다

    assert svc.get_package(game_id, "someone-else")["version"] == 1


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_the_list_carries_the_localized_name(db, svc):
    """목록이 **화면에 뜰 제목**을 로케일 맵째 내보낸다.

    실측(2026-08-27, 안드로이드): 영어 UI인데 목록 줄이 `틱택토 / v1 · no ratings`로
    떴다. 부제는 번역되는데 제목만 한국어였다 — 서버가 작가의 작업실 라벨(번역 없는
    단일 문자열)을 내보내고 있었기 때문이다. 계약의 metadata.name은 처음부터
    로케일 맵이었다("Localized display name").

    여기서 고르지 않는다. 고르는 일이 서버에 있으면 언어를 바꿀 때마다 목록을 다시
    받아야 한다 — 완성된 문자열 둘 중 하나를 고르는 일에 왕복을 넣을 이유가 없다.
    """
    game_id = _draft(db, _valid_definition(), name="작업실 라벨")
    svc.publish("u1", game_id)
    svc.set_visibility("u1", game_id, "public")

    row = svc.list_public()[0]
    assert row["names"] == {"ko": "틱택토", "en": "Tic-tac-toe"}
    # 작업실 라벨도 남는다 — 맵이 빈 옛 문서의 폴백이다.
    assert row["name"] == "작업실 라벨"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_a_definition_without_a_name_map_yields_an_empty_one(db, svc):
    """맵이 없으면 빈 맵이지 None이 아니다 — 클라이언트가 한 갈래만 보면 되게.

    발행이 스키마를 통과시키므로 공개 게임에 metadata.name이 없을 수는 없다. 다만
    이 함수는 **초안 문서**의 정의를 읽고, 초안은 깨진 채로도 저장된다(사양이다).
    """
    definition = _valid_definition()
    definition["metadata"] = {"name": {"ko": "틱택토"}}
    game_id = _draft(db, definition, name="작업실 라벨")
    svc.publish("u1", game_id)
    svc.set_visibility("u1", game_id, "public")
    # 발행 뒤 초안의 metadata를 통째로 지운다 — 작가가 편집 중인 상태.
    db.collection("studio_boardgames").document(game_id).update(
        {"definition": {k: v for k, v in definition.items() if k != "metadata"}})

    row = svc.list_public()[0]
    assert row["names"] == {}
    assert row["name"] == "작업실 라벨"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_going_private_again_takes_it_back_out(db, svc):
    game_id = _draft(db, _valid_definition())
    svc.publish("u1", game_id)
    svc.set_visibility("u1", game_id, "public")
    svc.set_visibility("u1", game_id, "private")

    assert svc.list_public() == []
    with pytest.raises(AppError):
        svc.get_package(game_id, "someone-else")
    # 주인은 계속 받는다 — 공개 전에 자기 게임을 런타임에서 돌려봐야 한다.
    assert svc.get_package(game_id, "u1")["version"] == 1


def test_an_unpublished_game_cannot_go_public(db, svc):
    game_id = _draft(db, {"id": "draft"})
    with pytest.raises(AppError) as e:
        svc.set_visibility("u1", game_id, "public")
    assert e.value.code == "STUDIO_BOARDGAME_NOT_PUBLISHED"


@pytest.mark.skipif(not FIXTURES.exists(), reason="liv_ay_contract가 옆에 없다")
def test_only_the_owner_switches_visibility(db, svc):
    game_id = _draft(db, _valid_definition(), uid="u1")
    svc.publish("u1", game_id)
    with pytest.raises(AppPermissionError):
        svc.set_visibility("u2", game_id, "public")


def test_unknown_visibility_is_refused(db, svc):
    game_id = _draft(db, {"id": "draft"})
    with pytest.raises(AppError) as e:
        svc.set_visibility("u1", game_id, "unlisted")
    assert e.value.code == "STUDIO_BOARDGAME_BAD_VISIBILITY"

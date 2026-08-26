"""룰북 — **플레이어가 게임을 열기 전에 읽는 것.**

PnP 테스트와 같은 태도로 계약 저장소의 실제 픽스처를 입력으로 쓴다. 손으로 만든
정의로는 "51개 게임을 다 설명할 수 있다"가 증명되지 않는다.
"""
import json
from pathlib import Path

import pytest

from app.domains.studio.services.boardgame_rulebook_service import rulebook

FIXTURES = Path(__file__).resolve().parents[2] / "liv_ay_contract" / "fixtures"


def _fixture(game_id: str) -> dict:
    path = FIXTURES / game_id / "definition.json"
    if not path.exists():
        pytest.skip(f"contract fixture {game_id} not checked out beside the backend")
    return json.loads(path.read_text(encoding="utf-8"))


def _all_fixtures() -> list[Path]:
    if not FIXTURES.exists():
        pytest.skip("contract fixtures not checked out beside the backend")
    return sorted(d for d in FIXTURES.iterdir() if (d / "definition.json").is_file())


def _texts(book: dict, key: str) -> list[str]:
    for section in book["sections"]:
        if section["key"] == key:
            return [line["text"] for line in section["lines"]]
    return []


def test_승리조건이_사람_말로_나온다():
    book = rulebook(_fixture("tic-tac-toe"), "ko")
    ending = _texts(book, "ending")
    # 프리미티브 이름(lineOfN)이 그대로 새어 나오면 플레이어가 읽을 수 없다.
    assert any("한 줄에 3개" in t for t in ending), ending
    assert not any("lineOfN" in t for t in ending), ending


def test_파라미터를_흘리지_않는다():
    # n이 빠지면 "줄을 만들면 이긴다"가 되어 오목과 구분되지 않는다.
    assert any("3" in t for t in _texts(rulebook(_fixture("tic-tac-toe"), "ko"), "ending"))
    assert any("5" in t for t in _texts(rulebook(_fixture("gomoku"), "ko"), "ending"))


def test_설계_노트는_플레이어에게_가지_않는다():
    # metadata.note는 어떤 매트릭스 셀을 실행하려고 만든 축소형인지를 적은 영어
    # 개발자용 글이다. 플레이어에게는 자기 게임 설명으로 읽힌다.
    book = rulebook(_fixture("tic-tac-toe"), "ko")
    assert all(s["key"] != "note" for s in book["sections"])
    assert "Reference game" not in json.dumps(book, ensure_ascii=False)


def test_언어를_따른다():
    assert rulebook(_fixture("tic-tac-toe"), "ko")["title"] == "틱택토"
    assert rulebook(_fixture("tic-tac-toe"), "en")["title"] == "Tic-tac-toe"
    assert any("in a row" in t for t in _texts(rulebook(_fixture("tic-tac-toe"), "en"), "ending"))


def test_모르는_프리미티브는_이름을_남긴다():
    # "알 수 없는 규칙"으로 덮으면 계약이 앞서 나갔다는 사실이 화면에서 사라진다.
    book = rulebook({"id": "x", "players": ["A"], "winConditions": [
        {"primitive": "somethingNew", "outcome": "subjectWins"}]}, "ko")
    assert any("somethingNew" in t for t in _texts(book, "ending"))


def test_비대칭_게임에서_누가_쓰는_수인지_남는다():
    book = rulebook({"id": "x", "players": ["A", "B"], "moves": [
        {"id": "m", "rule": "place", "players": ["A"]}]}, "ko")
    assert any("A" in t for t in _texts(book, "actions"))


def test_빈_정의도_실패하지_않는다():
    # 깨진 초안도 저장되는 저장소다. 없는 절은 그냥 건너뛴다.
    book = rulebook({}, "ko")
    assert book["sections"] == []
    assert book["players"] == 0


def test_픽스처_51개가_모두_읽을_수_있는_룰북이_된다():
    """하나라도 프리미티브 이름이 새면 그 게임은 플레이어에게 설명되지 않는다."""
    leaked = []
    for d in _all_fixtures():
        definition = json.loads((d / "definition.json").read_text(encoding="utf-8"))
        book = rulebook(definition, "ko")
        assert book["title"], d.name
        # 승리 조건은 모든 게임에 있다 — 없으면 끝나지 않는 게임이다.
        ending = _texts(book, "ending")
        assert ending, d.name
        # 우리가 아는 프리미티브인데 번역이 빠진 것을 찾는다. 계약이 새로 추가한
        # 것은 위 테스트가 허용하는 대로 이름이 남지만, 기존 것이 새면 누락이다.
        for wc in definition.get("winConditions") or []:
            name = wc.get("primitive", "")
            if name and any(name in t for t in ending) and name != "all":
                leaked.append(f"{d.name}: {name}")
    assert not leaked, f"번역이 빠진 프리미티브: {sorted(set(leaked))}"


# ── 산문 표가 계약을 따라가는지 ──────────────────────────────────────────────
#
# 이 표들은 닫혀 있다(§5 — 임포터 프롬프트는 스키마 enum에서 자동으로 뽑지만
# 룰북 산문은 사람이 쓴다). 계약이 규칙 하나를 추가하면 룰북은 **조용히** 그
# 규칙을 빼먹은 문서를 낸다 — 작가는 자기가 쓴 규칙이 사라진 걸 보게 된다.
# 실제로 trackMove 증분에서 그럴 뻔했다.

def _schema_enum(*path: str) -> set[str]:
    from app.domains.studio.contract import game_definition_schema

    node: object = game_definition_schema()
    for key in path:
        node = node[key]
    return set(node["enum"])


@pytest.mark.parametrize(
    ("table_ko", "table_en", "path"),
    [
        ("_RULE_KO", "_RULE_EN", ("properties", "moves", "items", "properties", "rule")),
        ("_WIN_KO", "_WIN_EN", ("properties", "winConditions", "items", "properties", "primitive")),
        ("_OUTCOME_KO", "_OUTCOME_EN", ("properties", "winConditions", "items", "properties", "outcome")),
    ],
)
def test_모든_계약_어휘가_산문을_갖는다(table_ko: str, table_en: str, path: tuple[str, ...]) -> None:
    from app.domains.studio.services import boardgame_rulebook_service as svc

    vocabulary = _schema_enum(*path)
    for name in (table_ko, table_en):
        missing = vocabulary - set(getattr(svc, name))
        assert not missing, f"{name}에 산문이 없는 어휘: {sorted(missing)}"


def test_한국어와_영어_표가_같은_어휘를_덮는다() -> None:
    # 한쪽에만 추가하면 그 언어의 룰북만 조용히 빈다.
    from app.domains.studio.services import boardgame_rulebook_service as svc

    for ko, en in (("_RULE_KO", "_RULE_EN"), ("_WIN_KO", "_WIN_EN"), ("_OUTCOME_KO", "_OUTCOME_EN")):
        assert set(getattr(svc, ko)) == set(getattr(svc, en)), f"{ko} ↔ {en} 불일치"


def test_수식어가_룰북에_나온다() -> None:
    """규칙 이름만으로는 게임이 안 되는 자리. 루도에서 잡기가 빠지면 룰북이
    "말을 옮긴다"만 말하고, 그 게임의 핵심이 사라진다."""
    from app.domains.studio.services.boardgame_rulebook_service import rulebook

    definition = {
        "moves": [
            {"id": "roll", "rule": "roll"},
            {"id": "walk", "rule": "trackMove", "hitReturn": True},
        ],
        "winConditions": [],
    }
    ko = [l["text"] for s in rulebook(definition, "ko")["sections"] for l in s["lines"]]
    assert any("처음 자리로 돌아간다" in t for t in ko), ko
    en = [l["text"] for s in rulebook(definition, "en")["sections"] for l in s["lines"]]
    assert any("back to where it started" in t for t in en), en


def test_수식어_표도_두_언어가_같은_어휘를_덮는다() -> None:
    from app.domains.studio.services import boardgame_rulebook_service as svc

    assert set(svc._MODIFIER_KO) == set(svc._MODIFIER_EN)

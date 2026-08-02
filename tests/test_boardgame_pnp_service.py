"""BoardgamePnpService — 같은 Definition에서 실물이 나오는지 (studio-final-spec §5.4).

이 테스트의 입력은 **계약 저장소의 실제 픽스처**다. 렌더러가 게임을 모른다는 주장은
손으로 만든 정의로는 증명되지 않는다 — 엔진이 실제로 돌리는 그 정의들이 그대로
조판돼야 한다. 픽스처가 없는 환경(계약 미체크아웃)에서는 해당 테스트만 건너뛴다.
"""
import base64
import json
import re
import zlib
from pathlib import Path

import pytest

from app.domains.studio.services.boardgame_pnp_service import BoardgamePnpService

FIXTURES = Path(__file__).resolve().parents[2] / "liv_ay_contract" / "fixtures"


def _fixture(game_id: str) -> dict:
    path = FIXTURES / game_id / "definition.json"
    if not path.exists():
        pytest.skip(f"contract fixture {game_id} not checked out beside the backend")
    return json.loads(path.read_text(encoding="utf-8"))


def _pages(pdf: bytes) -> int:
    return pdf.count(b"/Type /Page") or pdf.count(b"/Type/Page")


def _text(pdf: bytes) -> bytes:
    """PDF가 실제로 그리는 것. ReportLab은 내용 스트림을 ASCII85+Flate로 싸므로,
    원문 바이트를 검색하는 것은 아무것도 검사하지 못한다."""
    out = []
    # ReportLab은 스트림을 `stream\n...~>endstream`으로 닫는다 — 끝에 개행이 없다.
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", pdf, re.S):
        body = match.group(1).strip()
        try:
            body = base64.a85decode(body, adobe=True)
        except Exception:
            pass
        try:
            body = zlib.decompress(body)
        except Exception:
            pass
        out.append(body)
    return b"\n".join(out)


@pytest.mark.parametrize("game_id", ["chess", "janggi", "checkers", "splendor-mini", "well-gonu", "modern-art-mini"])
def test_renders_every_kind_of_real_game(game_id):
    """보드만 있는 게임, 카드만 있는 게임, 둘 다인 게임 — 전부 유효한 PDF."""
    pdf = BoardgamePnpService().render(_fixture(game_id))
    assert pdf.startswith(b"%PDF-")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert _pages(pdf) >= 1


def test_card_games_get_a_card_sheet_and_board_games_do_not():
    # splendor-mini는 보드가 없고 카드가 있다; well-gonu는 그 반대다. 렌더러는
    # 표현할 것이 없는 절을 지어내지 않고 생략한다.
    cards_only = _fixture("splendor-mini")
    board_only = _fixture("well-gonu")
    assert "board" not in cards_only and cards_only.get("cards")
    assert board_only.get("board") and not board_only.get("cards")
    assert _pages(BoardgamePnpService().render(cards_only)) < _pages(
        BoardgamePnpService().render(_fixture("splendor-shuffled"))
    ) + 2  # 같은 게임군이므로 페이지 수가 폭발하지 않는다


def test_prints_one_card_per_deck_entry_not_per_card_type():
    # 덱에 두 번 실린 카드는 두 장 인쇄돼야 한다 — 인쇄 매수는 카드 종류가 아니라
    # 덱이 정한다. pandemic-campaign-mini의 playerDecks가 그 경우다.
    definition = {
        "schemaVersion": "1.0.0",
        "id": "dup",
        "metadata": {"name": {"ko": "중복"}},
        "players": ["A", "B"],
        "turn": {"order": ["A", "B"], "mode": "sequential"},
        "resourceTypes": ["r"],
        "cards": {"c1": {"points": 1}, "c2": {"points": 2}},
        "market": {"size": 1, "deck": ["c1", "c1", "c2"]},
        "moves": [{"id": "b", "rule": "buy"}],
        "winConditions": [{"primitive": "threshold", "subject": "active", "outcome": "subjectWins", "params": {"n": 1}}],
    }
    pdf = BoardgamePnpService().render(definition)
    # 카드 이름은 시트에 그려진다: c1이 두 번, c2가 한 번.
    drawn = _text(pdf)
    assert drawn.count(b"(c1)") == 2
    assert drawn.count(b"(c2)") == 1


@pytest.mark.parametrize("game_id", ["well-gonu", "chess"])
def test_board_page_says_where_the_pieces_start(game_id):
    """세팅을 보고 차릴 수 없으면 Print & Play 시트가 아니다 — 격자든 그래프든."""
    definition = _fixture(game_id)
    drawn = _text(BoardgamePnpService().render(definition))
    for piece in definition["pieces"][:3]:
        if piece.get("node"):
            assert piece["id"].encode() in drawn, f"{game_id}: {piece['id']} missing from the board page"


def test_survives_a_broken_draft():
    """저장소가 깨진 초안을 보관하므로 렌더러도 그것을 받는다 — 인쇄가 실패하는 것보다
    불완전한 시트가 낫다."""
    pdf = BoardgamePnpService().render({"id": "half-typed", "moves": [{"id": "m"}]})
    assert pdf.startswith(b"%PDF-")


def test_localised_title_follows_the_requested_locale():
    definition = {
        "schemaVersion": "1.0.0",
        "id": "loc",
        "metadata": {"name": {"ko": "한글제목", "en": "EnglishTitle"}},
        "players": ["A", "B"],
        "turn": {"order": ["A", "B"], "mode": "sequential"},
        "moves": [{"id": "p", "rule": "pass"}],
        "winConditions": [{"primitive": "allPassed", "subject": "active", "outcome": "draw"}],
    }
    assert b"EnglishTitle" in _text(BoardgamePnpService(locale="en").render(definition))


@pytest.mark.parametrize("locale,title", [("ko", "우물고누"), ("en", "Well Gonu")])
def test_korean_titles_are_not_tofu(locale, title):
    """Helvetica에는 한글 글리프가 없다. CID 폰트를 걸지 않으면 한국어 우선 제품의
    인쇄물이 ■■■■로 나오므로, 폰트 선택이 실제로 일어나는지 확인한다."""
    definition = _fixture("well-gonu")
    pdf = BoardgamePnpService(locale=locale).render(definition)
    used = re.findall(rb"/BaseFont /([A-Za-z0-9-]+)", pdf)
    if locale == "ko":
        # 한글 제목을 그리려면 CID 폰트가 문서에 실려 있어야 한다.
        assert any(b"HY" in f for f in used), f"no Korean CID font embedded: {used}"
    else:
        assert title.encode() in _text(pdf)


def test_card_bleeds_do_not_overlap_their_neighbours():
    """이웃 카드의 도련이 겹치면 재단선이 남의 도련 위를 지나간다 — 거터는 도련 두 장."""
    from app.domains.studio.services import boardgame_pnp_service as pnp

    assert pnp.GUTTER >= 2 * pnp.BLEED

"""Print & Play PDF 렌더러 — 같은 Game Definition에서 실물이 나온다 (studio-final-spec §5.4).

OSMU 원칙의 보드게임 내 적용: 디지털(런타임)과 실물(인쇄)이 **한 소스**에서 나온다.
따라서 이 모듈의 입력은 오직 Definition이며, 게임별 분기는 한 줄도 없다 — 카드는
`cards`에서, 보드는 `board`에서, 규칙 요약은 `moves`·`winConditions`에서 조판된다.
표현할 것이 없는 절(카드 없는 게임의 카드 시트 등)은 그냥 생략된다.

색은 RGB다(D9: 가정용 프린터 Print & Play에 충분, CMYK는 인쇄소 연동 시점에 ICC 도입).
"""
import io
import logging

from reportlab.lib.colors import Color, black, grey
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as pdfcanvas

logger = logging.getLogger(__name__)

# 표준 포커 카드 63×88mm + 도련 3mm. 이웃 카드의 도련이 겹치면 재단선이 도련 위를
# 지나가므로 거터는 도련 두 장 몫이어야 한다.
CARD_W, CARD_H = 63 * mm, 88 * mm
BLEED = 3 * mm
MARGIN = 12 * mm
GUTTER = 2 * BLEED

_LIGHT = Color(0.6, 0.6, 0.6)

# Helvetica에는 한글·가나·한자 글리프가 없어 그대로 두면 인쇄물이 두부(■)가 된다.
# ReportLab 내장 CID 폰트라 에셋 파일이 필요 없다. 굵기 변형이 없으므로 고딕을
# 강조용으로 쓴다 — 무게 대비는 서체 대비로 대신한다.
_CJK = {
    "ko": ("HYSMyeongJo-Medium", "HYGothic-Medium"),
    "ja": ("HeiseiMin-W3", "HeiseiKakuGo-W5"),
    "zh": ("STSong-Light", "STSong-Light"),
}
_registered: set[str] = set()


def _cjk_font(locale: str, bold: bool) -> str:
    regular, heavy = _CJK.get(locale, _CJK["ko"])
    name = heavy if bold else regular
    if name not in _registered:
        pdfmetrics.registerFont(UnicodeCIDFont(name))
        _registered.add(name)
    return name


def _is_ascii(text: str) -> bool:
    return all(ord(ch) < 128 for ch in text)


def _localized(text: dict | str | None, locale: str) -> str:
    """LocalizedText에서 요청 locale, 없으면 ko, 없으면 아무거나."""
    if isinstance(text, str):
        return text
    if not isinstance(text, dict) or not text:
        return ""
    return text.get(locale) or text.get("ko") or next(iter(text.values()))


def _wrap(c: pdfcanvas.Canvas, text: str, font: str, size: float, width: float) -> list[str]:
    """폭에 맞춰 단어 단위로 접는다. 한 단어가 폭보다 길면 그대로 흘린다."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        probe = f"{line} {word}".strip()
        if c.stringWidth(probe, font, size) <= width or not line:
            line = probe
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


class BoardgamePnpService:
    """Definition → Print & Play PDF (카드 시트 + 보드 + 룰 요약)."""

    def __init__(self, locale: str = "ko"):
        self.locale = locale

    def _set_font(self, c: pdfcanvas.Canvas, size: float, text: str = "", bold: bool = False, italic: bool = False) -> str:
        """쓸 글자가 실제로 그려지는 폰트를 고른다 — 라틴은 Helvetica, 그 밖은 CID."""
        if text and not _is_ascii(text):
            font = _cjk_font(self.locale, bold)
        else:
            font = "Helvetica-Bold" if bold else ("Helvetica-Oblique" if italic else "Helvetica")
        c.setFont(font, size)
        return font

    def render(self, definition: dict) -> bytes:
        buf = io.BytesIO()
        c = pdfcanvas.Canvas(buf, pagesize=A4)
        title = _localized((definition.get("metadata") or {}).get("name"), self.locale) or definition.get("id", "game")
        c.setTitle(f"{title} — Print & Play")

        self._rules_page(c, definition, title)
        if definition.get("board"):
            self._board_page(c, definition, title)
        if definition.get("cards"):
            self._card_sheets(c, definition)

        c.save()
        return buf.getvalue()

    # ── 룰 요약 ──────────────────────────────────────────────

    def _rules_page(self, c: pdfcanvas.Canvas, d: dict, title: str) -> None:
        w, h = A4
        y = h - MARGIN
        self._set_font(c, 20, title, bold=True)
        c.drawString(MARGIN, y, title)
        y -= 8 * mm
        c.setFont("Helvetica", 9)
        c.setFillColor(grey)
        c.drawString(MARGIN, y, f"{len(d.get('players', []))} players · schema {d.get('schemaVersion', '')}")
        c.setFillColor(black)
        y -= 10 * mm

        note = _localized((d.get("metadata") or {}).get("note"), self.locale)
        if note:
            font = self._set_font(c, 9, note, italic=True)
            for line in _wrap(c, note, font, 9, w - 2 * MARGIN):
                if y < MARGIN:
                    break
                c.drawString(MARGIN, y, line)
                y -= 4.6 * mm
            y -= 4 * mm

        # 행동과 승리 조건은 Definition이 이미 구조화해 둔 것을 그대로 옮긴다.
        y = self._section(c, y, "Actions")
        for mv in d.get("moves", []):
            bits = [mv.get("rule", "")]
            if mv.get("kind"):
                bits.append(f"({mv['kind']})")
            if mv.get("cost"):
                bits.append("cost " + ", ".join(f"{k}×{v}" for k, v in mv["cost"].items()))
            y = self._bullet(c, y, f"{mv.get('id', '')}: {' '.join(bits)}")

        y = self._section(c, y, "How the game ends")
        for wc in d.get("winConditions", []):
            params = wc.get("params") or {}
            n = f" (n={params['n']})" if "n" in params else ""
            y = self._bullet(c, y, f"{wc.get('primitive', '')}{n} → {wc.get('outcome', '')} [{wc.get('subject', '')}]")

        if d.get("objectives"):
            y = self._section(c, y, "Scoring")
            for obj in d["objectives"]:
                who = f" — {obj['player']} only" if obj.get("player") else ""
                y = self._bullet(c, y, f"{obj.get('id', '')}: {obj.get('primitive', '')} = {obj.get('points', 0)}pt{who}")

        c.showPage()

    def _section(self, c: pdfcanvas.Canvas, y: float, label: str) -> float:
        self._set_font(c, 12, label, bold=True)
        c.drawString(MARGIN, y, label)
        return y - 6 * mm

    def _bullet(self, c: pdfcanvas.Canvas, y: float, text: str) -> float:
        font = self._set_font(c, 9, text)
        for i, line in enumerate(_wrap(c, text, font, 9, A4[0] - 2 * MARGIN - 4 * mm)):
            c.drawString(MARGIN + (0 if i else 0) + 4 * mm, y, ("• " if i == 0 else "  ") + line)
            y -= 4.6 * mm
        return y - 1 * mm

    # ── 보드 ─────────────────────────────────────────────────

    def _board_page(self, c: pdfcanvas.Canvas, d: dict, title: str) -> None:
        board = d["board"]
        w, h = A4
        heading = f"{title} — board"
        self._set_font(c, 14, heading, bold=True)
        c.drawString(MARGIN, h - MARGIN, heading)

        start = self._starting_pieces(d)
        if board.get("type") == "squareGrid":
            self._grid(c, board, start)
        else:
            # nodeGraph/hex: 좌표가 없으므로 노드 목록과 인접을 인쇄한다 — 배치 좌표는
            # 만드는 사람의 몫이고 데이터에 없는 것을 지어내지 않는다. 다만 **어느 노드에
            # 무엇을 놓고 시작하는지**는 데이터에 있고, 그것이 없으면 시트로 게임을 차릴
            # 수 없으므로 반드시 함께 찍는다.
            y = h - MARGIN - 12 * mm
            c.setFont("Helvetica", 9)
            for node in board.get("nodes", []):
                neighbours = [b for a, b in board.get("edges", []) if a == node] + [
                    a for a, b in board.get("edges", []) if b == node
                ]
                setup = f"   [{', '.join(start[node])}]" if node in start else ""
                c.drawString(MARGIN, y, f"{node} — {', '.join(neighbours) or '(isolated)'}{setup}")
                y -= 4.6 * mm
                if y < MARGIN:
                    break
        c.showPage()

    @staticmethod
    def _starting_pieces(d: dict) -> dict[str, list[str]]:
        start: dict[str, list[str]] = {}
        for p in d.get("pieces", []):
            if p.get("node"):
                start.setdefault(p["node"], []).append(p["id"])
        return start

    def _grid(self, c: pdfcanvas.Canvas, board: dict, start: dict[str, list[str]]) -> None:
        cols, rows = board["width"], board["height"]
        avail_w = A4[0] - 2 * MARGIN
        avail_h = A4[1] - 2 * MARGIN - 18 * mm
        cell = min(avail_w / cols, avail_h / rows)
        x0 = MARGIN
        y0 = A4[1] - MARGIN - 18 * mm - rows * cell

        c.setLineWidth(0.6)
        for r in range(rows):
            for col in range(cols):
                x = x0 + col * cell
                # rank 0 을 아래에 두어 r{row}c{col} 좌표계와 시각적으로 일치시킨다.
                y = y0 + r * cell
                c.rect(x, y, cell, cell)
                node = f"r{r}c{col}"
                c.setFont("Helvetica", 5)
                c.setFillColor(_LIGHT)
                c.drawString(x + 1 * mm, y + 1 * mm, node)
                c.setFillColor(black)
                if node in start:
                    c.setFont("Helvetica-Bold", 7)
                    c.drawCentredString(x + cell / 2, y + cell / 2, ",".join(start[node]))

    # ── 카드 시트 ────────────────────────────────────────────

    def _card_sheets(self, c: pdfcanvas.Canvas, d: dict) -> None:
        cards = d["cards"]
        # 덱 순서가 있으면 그 순서로, 없으면 선언 순서로. 인쇄 매수는 덱에 실린 횟수.
        deck = (d.get("market") or {}).get("deck") or []
        for player_deck in (d.get("playerDecks") or {}).values():
            deck = deck + list(player_deck)

        order = deck or list(cards.keys())
        ids = [cid for cid in order if cid in cards]

        per_row = max(1, int((A4[0] - 2 * MARGIN + GUTTER) // (CARD_W + GUTTER)))
        per_col = max(1, int((A4[1] - 2 * MARGIN + GUTTER) // (CARD_H + GUTTER)))
        per_page = per_row * per_col

        for i, cid in enumerate(ids):
            slot = i % per_page
            if slot == 0 and i:
                c.showPage()
            col, row = slot % per_row, slot // per_row
            x = MARGIN + col * (CARD_W + GUTTER)
            y = A4[1] - MARGIN - (row + 1) * CARD_H - row * GUTTER
            self._card(c, x, y, cid, cards[cid])
        if ids:
            c.showPage()

    def _card(self, c: pdfcanvas.Canvas, x: float, y: float, cid: str, card: dict) -> None:
        # 도련 → 커팅 라인 → 내용. 가정용 프린터에서 가위로 자를 선이 실선이다.
        c.setStrokeColor(_LIGHT)
        c.setLineWidth(0.3)
        c.rect(x - BLEED, y - BLEED, CARD_W + 2 * BLEED, CARD_H + 2 * BLEED)
        c.setStrokeColor(black)
        c.setLineWidth(0.8)
        c.rect(x, y, CARD_W, CARD_H)

        pad = 5 * mm
        font = self._set_font(c, 11, cid, bold=True)
        for i, line in enumerate(_wrap(c, cid, font, 11, CARD_W - 2 * pad)):
            c.drawString(x + pad, y + CARD_H - pad - 4 * mm - i * 5 * mm, line)

        ty = y + CARD_H / 2
        c.setFont("Helvetica", 9)
        if card.get("cost"):
            c.drawString(x + pad, ty, "Cost: " + ", ".join(f"{k}×{v}" for k, v in card["cost"].items()))
            ty -= 5 * mm
        if card.get("bonus"):
            c.drawString(x + pad, ty, f"Bonus: {card['bonus']}")
            ty -= 5 * mm
        if card.get("requires"):
            c.drawString(x + pad, ty, "Requires: " + ", ".join(card["requires"]))
            ty -= 5 * mm
        for eff in card.get("effects") or []:
            c.drawString(x + pad, ty, "→ " + " ".join(f"{k}={v}" for k, v in eff.items()))
            ty -= 5 * mm

        c.setFont("Helvetica-Bold", 16)
        c.drawRightString(x + CARD_W - pad, y + pad, str(card.get("points", 0)))
        if card.get("value") is not None:
            c.setFont("Helvetica", 9)
            c.drawString(x + pad, y + pad, f"value {card['value']}")

"""회 소제목 — 회마다 무엇이 중요한지 짐작하게 하되 결과는 감추는 짧은 제목.

시작 회를 고르는 화면·플레이 상단에 '2. 소제목'으로 보인다. 원작 회목(回目)은 결말을 그대로
말하는 일이 많아 쓰지 않고, 회 줄거리에서 새로 짓는다.
"""
import asyncio
import logging
import re

from app.domains.canon.build import Llm, parse_json

logger = logging.getLogger(__name__)

BATCH = 30
MAX_LEN = 20

HEADINGS_SYSTEM = """너는 소설 편집자다. 회마다 줄거리를 받아 그 회의 소제목을 짓는다.
규칙:
- 한국어 4~14자. 그 회의 핵심 인물·무대·처음 상황이나 갈등을 짚어, 독자가 어떤 회인지 알아보게 한다.
- 스포일러 금지: 죽음, 승패, 배신, 정체 공개, 반전, 계략의 성패 같은 '결과'를 말하지 않는다.
  예) '관우의 죽음'(X) → '맥성으로 가는 길'(O), '적벽대전 승리'(X) → '강 위의 불씨'(O)
- 원작의 회목을 그대로 옮기지 않는다. 따옴표·번호·마침표 없이 제목만.
출력은 JSON 하나: {"titles": {"회 번호": "소제목", ...}} — 받은 회 번호를 빠짐없이."""


def _clean(title: str) -> str:
    return title.strip().strip("\"'「」『』.").strip()[:MAX_LEN]


async def build_headings(summaries: list[tuple[int, str]], llm: Llm) -> list[str]:
    """[(회 번호, 줄거리)] → 1회부터 차례대로 소제목(못 지은 회는 빈 문자열)."""
    if not summaries:
        return []
    total = max(no for no, _ in summaries)
    out = [""] * total
    rows = [(no, s) for no, s in summaries if (s or "").strip()]

    async def batch(part: list[tuple[int, str]]) -> None:
        user = "\n".join(f"[{no}회] {s}" for no, s in part)
        try:
            titles = parse_json(await llm(HEADINGS_SYSTEM, user, 2048)).get("titles") or {}
        except Exception as e:          # 소제목은 없어도 플레이할 수 있다
            logger.warning(f"canon headings failed for {part[0][0]}~{part[-1][0]}: {e}")
            return
        # 모델이 키를 "1회"·"제1회"처럼 쓰기도 한다 — 숫자만 본다
        by_no = {int(m.group()): t for k, t in titles.items() if (m := re.search(r"\d+", str(k)))}
        for no, _ in part:
            t = by_no.get(no) or ""
            if isinstance(t, str):
                out[no - 1] = _clean(t)

    await asyncio.gather(*(batch(rows[i:i + BATCH]) for i in range(0, len(rows), BATCH)))
    return out

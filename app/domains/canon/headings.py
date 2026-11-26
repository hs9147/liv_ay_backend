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
- 스포일러 금지: 그 회를 읽기 전 독자가 아는 것까지만 쓴다. 죽음, 승패, 배신, 정체 공개, 반전, 계략의 성패,
  누가 범인·가해자인지, 사건이 어떻게 끝나는지 같은 '결과'는 말하지도 암시하지도 않는다.
  결과를 알려 주는 낱말(승리·패배·죽음·최후·몰락·멸망·함락·배신·정체·진실·범인·가해자·결말 등)은 쓰지 않는다.
  예) '관우의 죽음'(X) → '맥성으로 가는 길'(O), '적벽대전 승리'(X) → '강 위의 불씨'(O),
      '우이 전투의 승리'(X) → '우이로 향하는 군사'(O), '가해자의 얼굴'(X) → '흔들리는 기억'(O)
- 원작의 회목을 그대로 옮기지 않는다. 따옴표·번호·마침표 없이 제목만.
출력은 JSON 하나: {"titles": {"회 번호": "소제목", ...}} — 받은 회 번호를 빠짐없이."""


# 결과를 드러내는 낱말 — 소제목에 들어가면 주어만 남겨 한 번 다시 짓게 하고, 그래도 들어가면 버린다(회 번호로 보인다)
SPOILER_WORDS = ("승리", "승전", "대승", "완승", "패배", "패전", "대패", "참패", "죽음", "사망", "전사", "최후",
                 "몰락", "멸망", "함락", "살해", "처형", "배신", "정체", "진실", "범인", "가해자", "결말", "반전")


def spoils(title: str) -> bool:
    return any(w in title for w in SPOILER_WORDS)


def _clean(title: str) -> str:
    return title.strip().strip("\"'「」『』.").strip()[:MAX_LEN]


async def build_headings(summaries: list[tuple[int, str]], llm: Llm) -> list[str]:
    """[(회 번호, 줄거리)] → 1회부터 차례대로 소제목(못 지은 회는 빈 문자열)."""
    if not summaries:
        return []
    total = max(no for no, _ in summaries)
    out = [""] * total
    rows = [(no, s) for no, s in summaries if (s or "").strip()]

    async def batch(part: list[tuple[int, str]], retry: bool = True) -> None:
        user = "\n".join(f"[{no}회] {s}" for no, s in part)
        if not retry:
            user += ("\n\n(앞서 지은 소제목이 결과를 드러냈다. 이번에는 주어만 남겨라 — 그 회를 이끄는 인물이나 무리를 "
                     "가리키는 짧은 명사구만 쓰고, 무엇을 했는지·어떻게 됐는지는 빼라. 예) '우이 전투의 승리' → '손견의 군사')")
        try:
            titles = parse_json(await llm(HEADINGS_SYSTEM, user, 2048)).get("titles") or {}
        except Exception as e:          # 소제목은 없어도 플레이할 수 있다
            logger.warning(f"canon headings failed for {part[0][0]}~{part[-1][0]}: {e}")
            return
        # 모델이 키를 "1회"·"제1회"처럼 쓰기도 한다 — 숫자만 본다
        by_no = {int(m.group()): t for k, t in titles.items() if (m := re.search(r"\d+", str(k)))}
        again = []
        for no, summary in part:
            t = by_no.get(no) or ""
            t = _clean(t) if isinstance(t, str) else ""
            if spoils(t):
                t = ""
                again.append((no, summary))
            out[no - 1] = t
        if again and retry:
            await batch(again, retry=False)

    await asyncio.gather(*(batch(rows[i:i + BATCH]) for i in range(0, len(rows), BATCH)))
    return out

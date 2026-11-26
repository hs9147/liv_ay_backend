import asyncio
import json

from app.domains.canon.headings import BATCH, HEADINGS_SYSTEM, build_headings


def test_headings_in_chapter_order_batched_and_cleaned():
    calls = []

    async def llm(system, user, max_tokens):
        assert system == HEADINGS_SYSTEM
        nos = [int(line[1:line.index("회]")]) for line in user.splitlines()]
        calls.append(nos)
        return json.dumps({"titles": {(f"{n}회" if n % 2 else str(n)): f"「제목{n}」" for n in nos if n != 3}}, ensure_ascii=False)

    rows = [(n, f"{n}회 줄거리") for n in range(1, BATCH + 6)]
    rows[4] = (5, "")                       # 줄거리 없는 회는 묻지 않는다
    out = asyncio.run(build_headings(rows, llm))
    assert len(out) == BATCH + 5
    assert out[0] == "제목1" and out[2] == "" and out[4] == ""
    assert out[-1] == f"제목{BATCH + 5}"
    assert len(calls) == 2 and 5 not in calls[0]


def test_headings_survive_llm_failure():
    async def llm(system, user, max_tokens):
        raise ValueError("bad json")

    assert asyncio.run(build_headings([(1, "a"), (2, "b")], llm)) == ["", ""]
    assert asyncio.run(build_headings([], llm)) == []

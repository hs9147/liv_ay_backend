"""조립(assemble) — 장면 하나에 필요한 만큼만 도서관에서 꺼내 프롬프트용 글로 묶는다.

원작 길이와 상관없이 예산(토큰) 안에서 층별로 채운다. 장면 시점(pointer, 회)을 넘는 회의
요약·사건·원문은 꺼내지 않는다. 인물 카드도 처음 등장한 회의 소개와 pointer까지의 행적만 쓴다.
"""
from app.domains.canon.build import Embed, default_embed
from app.domains.canon.profile import profile_text
from app.domains.canon.segment import estimate_tokens
from app.domains.canon.store import CanonStore
from app.domains.canon.world import places_up_to

DEFAULT_BUDGET = 30_000
MAX_CARDS = 12
RECENT_ROLE_CHAPTERS = 20   # 인물 행적은 pointer 앞 이만큼의 회에서만
CHUNK_CANDIDATES = 12

# 층별 예산 비율(남는 몫은 원문 층으로)
SHARES = {"story": 0.10, "recent": 0.15, "cards": 0.30, "events": 0.15, "places": 0.05}


def _fit(lines: list[str], budget: int, newest_first: bool = False) -> list[str]:
    """예산 안에 들어가는 만큼만. newest_first면 뒤(최근)부터 채우고 원래 순서로 돌려준다."""
    seq = list(reversed(lines)) if newest_first else lines
    out, used = [], 0
    for line in seq:
        cost = estimate_tokens(line)
        if used + cost > budget:
            break
        out.append(line)
        used += cost
    return list(reversed(out)) if newest_first else out


def _mentioned(characters: list[dict], scene_text: str, names: list[str]) -> list[dict]:
    wanted = {n.strip() for n in names if n and n.strip()}
    hits = []
    for c in characters:
        keys = [c["name"], *(c.get("aliases") or [])]
        if any(k in wanted for k in keys) or any(len(k) >= 2 and k in scene_text for k in keys):
            hits.append(c)
    return hits


async def assemble(store: CanonStore, content_id: str, pointer: int, scene_text: str = "",
                   names: list[str] | None = None, budget: int = DEFAULT_BUDGET,
                   embed: Embed = default_embed, place: str = "") -> str:
    """도서관에서 꺼낸 컨텍스트 글. 도서관이 비어 있으면 빈 문자열이다(예전 필드로 폴백하지 않는다)."""
    chapters = await store.get("canon_chapters", content_id, chapter_to=pointer)
    if not chapters:
        return ""
    chapters.sort(key=lambda c: c["chapter_no"])
    arc_no = chapters[-1]["arc_no"]
    sections: list[tuple[str, list[str]]] = []
    spent = 0

    def add(title: str, lines: list[str]) -> None:
        nonlocal spent
        if lines:
            sections.append((title, lines))
            spent += sum(estimate_tokens(line) for line in lines)

    # 1) 지금까지의 줄거리: pointer 전에 끝난 대목들
    arcs = sorted(await store.get("canon_arcs", content_id), key=lambda a: a["arc_no"])
    add("지금까지의 줄거리", _fit(
        [f"[{a['chapter_from']}~{a['chapter_to']}회] {a['summary']}" for a in arcs
         if a["arc_no"] < arc_no and a["summary"]],
        int(budget * SHARES["story"]), newest_first=True))

    # 2) 지금 대목: 이 대목의 처음부터 pointer까지 회 요약
    add("지금 대목", _fit(
        [f"[{c['chapter_no']}회 {c['title']}] {c['summary']}" for c in chapters
         if c["arc_no"] == arc_no and c["summary"]],
        int(budget * SHARES["recent"]), newest_first=True))

    # 3) 인물: 장면 인물 + 장면 글에 이름·별칭이 나온 인물, pointer까지 등장한 사람만
    people = [c for c in await store.get("canon_characters", content_id) if c["first_chapter"] <= pointer]
    hits = sorted(_mentioned(people, scene_text, names or []), key=lambda c: -c["appearances"])[:MAX_CARDS]
    if hits:
        ids = {c["character_id"] for c in hits}
        roles: dict[str, list[tuple[int, str]]] = {}
        for a in await store.get("canon_appearances", content_id,
                                 chapter_from=max(1, pointer - RECENT_ROLE_CHAPTERS), chapter_to=pointer):
            if a["character_id"] in ids and a["role"]:
                roles.setdefault(a["character_id"], []).append((a["chapter_no"], a["role"]))
        cards = []
        for c in hits:
            head = c["name"] + (f" ({', '.join(c['aliases'][:5])})" if c.get("aliases") else "")
            parts = [head, c["faction"], c["description"]]
            if c.get("death_chapter") and c["death_chapter"] <= pointer:
                parts.append(f"{c['death_chapter']}회에서 죽음")
            recent = sorted(roles.get(c["character_id"], []))[-3:]
            if recent:
                parts.append("최근 행적: " + " / ".join(f"{n}회 {r}" for n, r in recent))
            # 지금 장면에 있는 인물은 연기할 수 있게 인물 노트를 붙인다(이름만 스친 인물은 빼서 예산을 아낀다)
            if c["name"] in (names or []) and (note := profile_text(c)):
                parts.append(f"[인물 노트] {note}")
            cards.append(" · ".join(p for p in parts if p))
        add("등장인물", _fit(cards, int(budget * SHARES["cards"])))

    # 3.5) 장소: pointer까지 원작에 나온 주요 장소, 지금 장소에서 있었던 원작 사건
    seen = await store.get("canon_events", content_id, chapter_to=pointer)
    top = places_up_to(seen, pointer)
    lines = ["주요 장소: " + ", ".join(f"{p}({n}회~)" for p, n in top)] if top else []
    here = place.strip()
    if here:
        past = sorted((e for e in seen if e.get("place") and (here in e["place"] or e["place"] in here)),
                      key=lambda e: (e["chapter_no"], e["event_no"]))[-3:]
        lines += [f"{here}에서 있었던 일: [{e['chapter_no']}회] {e['summary']}" for e in past]
    add("장소", _fit(lines, int(budget * SHARES["places"])))

    # 4) 사건: pointer와 그 앞 두 회
    events = sorted(await store.get("canon_events", content_id, chapter_from=max(1, pointer - 2), chapter_to=pointer),
                    key=lambda e: (e["chapter_no"], e["event_no"]))
    add("최근 사건", _fit(
        [f"[{e['chapter_no']}회] {e['summary']}" + (f" ({e['place']})" if e["place"] else "") for e in events],
        int(budget * SHARES["events"]), newest_first=True))

    # 5) 원문: 남은 예산 전부, 장면 글로 검색(pointer까지)
    if scene_text.strip():
        vec = (await embed([scene_text[:2000]]) or [[]])[0]
        if vec:
            hits = await store.match_chunks(content_id, vec, CHUNK_CANDIDATES, pointer)
            add("원작 발췌", _fit([f"[{h['chapter_no']}회] {h['text']}" for h in hits], budget - spent))

    return "\n\n".join(f"## {title}\n" + "\n".join(lines) for title, lines in sections)

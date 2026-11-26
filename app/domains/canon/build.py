"""짓기(build) — 원문 하나에서 회·조각·인물·사건·대목을 처음부터 다시 만든다.

콘텐츠 단위로 통째로 지우고 다시 넣는다. 예전 추출물(characters·events·scenes)은 보지 않는다.
LLM과 임베딩은 주입한다(기본: Vertex의 generate_json, text-multilingual-embedding-002).
"""
from dataclasses import dataclass, field
import functools
import json
import logging
import re
from typing import Awaitable, Callable

from app.domains.canon.segment import Chapter, split_chapters, split_chunks
from app.domains.canon.store import CanonStore

logger = logging.getLogger(__name__)

Llm = Callable[[str, str, int], Awaitable[str]]          # (system, user, max_tokens) -> JSON 원문
Embed = Callable[[list[str]], Awaitable[list[list[float]]]]

ARC_SIZE = 10
ROSTER_LIMIT = 400        # 회 추출에 같이 주는 기존 인물 명단(비중순)

CHAPTER_SYSTEM = """너는 긴 소설을 한 회씩 읽고 정리하는 편집자다. 주어진 회의 원문만 근거로 JSON 하나를 낸다.
출력은 한국어. 인물 이름은 한국 독자에게 익숙한 표기로(한문이면 한국 한자음: 劉備→유비, 字 玄德→현덕).
'기존 인물' 명단에 있는 사람이면 반드시 그 대표 이름을 그대로 쓴다. 새 인물만 새 이름을 쓴다.
형식:
{"summary": "이 회의 줄거리 3~5문장",
 "characters": [{"name": "대표 이름", "aliases": ["자·호·관직 호칭 등 원문에서 이 사람을 부른 다른 이름"],
                 "faction": "이 회 시점의 소속(없으면 빈 문자열)",
                 "description": "이 회까지 드러난 사실만으로 쓴 한 줄 소개",
                 "role": "이 회에서 한 일 한 줄", "died": false}],
 "events": [{"summary": "사건 한 줄", "characters": ["대표 이름"], "place": "장소(없으면 빈 문자열)"}]}
이름만 스치듯 나오는 사람도 이름이 있으면 characters에 넣는다."""

ARC_SYSTEM = """너는 소설 편집자다. 연속된 회들의 요약을 받아 그 대목 전체를 5~8문장으로 요약한다.
출력은 한국어 JSON 하나: {"summary": "..."}"""

OVERVIEW_SYSTEM = """너는 소설 편집자다. 대목 요약들을 받아 작품 전체 줄거리를 10~15문장으로 쓴다.
출력은 한국어 JSON 하나: {"summary": "..."}"""


def parse_json(raw: str) -> dict:
    """```json 울타리를 벗기고 첫 JSON 객체를 읽는다."""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    start = raw.find("{")
    return json.loads(raw[start:] if start > 0 else raw)


async def default_llm(system: str, user: str, max_tokens: int, is_adult: bool = False) -> str:
    from app.shared.vertex_ai_service import VertexAIService
    raw, _ = await VertexAIService().generate_json(system, user, max_output_tokens=max_tokens, is_adult=is_adult)
    return raw


async def default_embed(texts: list[str]) -> list[list[float]]:
    from app.shared.embedding_service import generate_embeddings
    return await generate_embeddings(texts)


@dataclass
class _Person:
    character_id: str
    name: str
    aliases: list[str] = field(default_factory=list)
    faction: str = ""
    description: str = ""
    first_chapter: int = 0
    last_chapter: int = 0
    death_chapter: int | None = None
    appearances: int = 0


class Registry:
    """인물 명부. 대표 이름이나 별칭이 겹치면 같은 사람이다."""

    def __init__(self):
        self.people: dict[str, _Person] = {}
        self._index: dict[str, str] = {}

    def resolve(self, names: list[str]) -> str | None:
        for n in names:
            cid = self._index.get(n.strip())
            if cid:
                return cid
        return None

    def add(self, chapter_no: int, c: dict) -> str:
        name = (c.get("name") or "").strip()
        aliases = [a.strip() for a in c.get("aliases") or [] if a and a.strip() and a.strip() != name]
        cid = self.resolve([name, *aliases])
        if cid is None:
            cid = f"c{len(self.people) + 1}"
            # 처음 나온 회의 소개·소속을 카드에 쓴다 — 뒤 회의 사실이 앞 장면으로 새지 않게
            self.people[cid] = _Person(cid, name, first_chapter=chapter_no,
                                       faction=c.get("faction") or "", description=c.get("description") or "")
        p = self.people[cid]
        for a in [name, *aliases]:
            if a and a != p.name and a not in p.aliases:
                p.aliases.append(a)
            self._index.setdefault(a, cid)
        p.last_chapter = max(p.last_chapter, chapter_no)
        p.appearances += 1
        if c.get("died") and p.death_chapter is None:
            p.death_chapter = chapter_no
        return cid

    def roster(self, limit: int = ROSTER_LIMIT) -> list[str]:
        top = sorted(self.people.values(), key=lambda p: -p.appearances)[:limit]
        return [f"{p.name}({', '.join(p.aliases[:4])})" if p.aliases else p.name for p in top]


class CanonBuilder:
    def __init__(self, store: CanonStore, llm: Llm = default_llm, embed: Embed = default_embed,
                 arc_size: int = ARC_SIZE, is_adult: bool = False):
        # 성인 작품은 안전 필터를 풀어야 한다 — 안 풀면 회 추출이 통째로 거절된다.
        if is_adult and llm is default_llm:
            llm = functools.partial(default_llm, is_adult=True)
        self.store, self.llm, self.embed, self.arc_size = store, llm, embed, arc_size

    async def _extract(self, chapter: Chapter, text: str, roster: list[str]) -> dict:
        user = (f"기존 인물: {', '.join(roster) if roster else '(없음)'}\n\n"
                f"[{chapter.title}]\n{text}")
        for attempt in (1, 2):
            try:
                return parse_json(await self.llm(CHAPTER_SYSTEM, user, 8192))
            except (ValueError, json.JSONDecodeError) as e:
                logger.warning(f"canon chapter {chapter.no} JSON failed (try {attempt}): {e}")
        raise ValueError(f"chapter {chapter.no}: extraction returned no valid JSON")

    async def build(self, content_id: str, text: str, max_chapters: int | None = None) -> dict:
        """처음부터 다시 짓는다. max_chapters를 주면 앞 회만(시험용)."""
        await self.store.clear(content_id)
        chapters = split_chapters(text)[:max_chapters] if max_chapters else split_chapters(text)
        reg = Registry()
        failed: list[int] = []
        summaries: dict[int, str] = {}

        for ch in chapters:
            body = text[ch.start:ch.end]
            chunks = split_chunks(body)
            vectors = await self.embed(chunks) if chunks else []
            await self.store.put("canon_chunks", [
                {"content_id": content_id, "chapter_no": ch.no, "chunk_no": i, "text": t, "embedding": v}
                for i, (t, v) in enumerate(zip(chunks, vectors))
            ])
            try:
                data = await self._extract(ch, body, reg.roster())
            except ValueError as e:
                logger.error(str(e))
                failed.append(ch.no)
                data = {}
            summaries[ch.no] = data.get("summary") or ""
            appearances = {}
            for c in data.get("characters") or []:
                if (c.get("name") or "").strip():
                    cid = reg.add(ch.no, c)
                    appearances[cid] = c.get("role") or ""
            await self.store.put("canon_chapters", [{
                "content_id": content_id, "chapter_no": ch.no, "title": ch.title,
                "start_pos": ch.start, "end_pos": ch.end, "summary": summaries[ch.no],
                "arc_no": (ch.no - 1) // self.arc_size + 1,
            }])
            await self.store.put("canon_appearances", [
                {"content_id": content_id, "character_id": cid, "chapter_no": ch.no, "role": role}
                for cid, role in appearances.items()
            ])
            await self.store.put("canon_events", [
                {"content_id": content_id, "chapter_no": ch.no, "event_no": i,
                 "summary": e.get("summary") or "", "place": e.get("place") or "",
                 "characters": [reg.people[cid].name for n in e.get("characters") or []
                                if (cid := reg.resolve([n]))]}
                for i, e in enumerate(data.get("events") or []) if e.get("summary")
            ])
            logger.info(f"canon {content_id} chapter {ch.no}/{len(chapters)}: "
                        f"{len(appearances)} characters, {len(reg.people)} total")

        await self.store.put("canon_characters", [
            {"content_id": content_id, **vars(p)} for p in reg.people.values()
        ])

        arcs = []
        for arc_no, i in enumerate(range(0, len(chapters), self.arc_size), start=1):
            group = chapters[i:i + self.arc_size]
            joined = "\n".join(f"[{c.no}회] {summaries[c.no]}" for c in group if summaries[c.no])
            summary = parse_json(await self.llm(ARC_SYSTEM, joined, 2048)).get("summary", "") if joined else ""
            arcs.append({"content_id": content_id, "arc_no": arc_no, "chapter_from": group[0].no,
                         "chapter_to": group[-1].no, "summary": summary})
        await self.store.put("canon_arcs", arcs)

        arc_text = "\n".join(f"[{a['chapter_from']}~{a['chapter_to']}회] {a['summary']}" for a in arcs if a["summary"])
        overview = parse_json(await self.llm(OVERVIEW_SYSTEM, arc_text, 4096)).get("summary", "") if arc_text else ""

        from app.domains.canon.headings import build_headings
        from app.domains.canon.profile import build_profiles
        from app.domains.canon.world import build_world
        profiles = await build_profiles(self.store, content_id, self.llm)
        world = await build_world(text, list(summaries.items()),
                                  await self.store.get("canon_events", content_id), self.llm)
        headings = await build_headings(list(summaries.items()), self.llm)
        return {"chapters": len(chapters), "characters": len(reg.people), "arcs": len(arcs),
                "failed_chapters": failed, "overview": overview, "profiles": profiles, "world": world,
                "chapter_titles": headings}

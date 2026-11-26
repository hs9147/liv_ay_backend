"""도서관 저장소 — Postgres(asyncpg)와 Supabase(PostgREST) 두 벌.

선택 규칙은 `app.shared.vector_store`와 같다: POSTGRES_DSN이 있으면 Postgres, 없으면 Supabase.
테이블 정의는 supabase_migrations/008_canon.sql이 원천이다.
"""
import logging
from typing import Optional, Protocol

from app.shared.vector_store import _vec

logger = logging.getLogger(__name__)

TABLES = ("canon_chunks", "canon_appearances", "canon_events", "canon_chapters", "canon_characters", "canon_arcs")

# 각 테이블에 넣는 열(순서 고정 — Postgres INSERT에 그대로 쓴다)
COLUMNS = {
    "canon_chapters": ("content_id", "chapter_no", "title", "start_pos", "end_pos", "summary", "arc_no"),
    "canon_chunks": ("content_id", "chapter_no", "chunk_no", "text", "embedding"),
    "canon_characters": ("content_id", "character_id", "name", "aliases", "faction", "description",
                         "first_chapter", "last_chapter", "death_chapter", "appearances", "profile"),
    "canon_appearances": ("content_id", "character_id", "chapter_no", "role"),
    "canon_events": ("content_id", "chapter_no", "event_no", "summary", "characters", "place"),
    "canon_arcs": ("content_id", "arc_no", "chapter_from", "chapter_to", "summary"),
}


# 창작자가 다듬을 수 있는 인물 카드 칸
EDITABLE = ("description", "faction")
# 저장소가 고칠 수 있는 칸 — 창작자 칸 + 도서관이 만드는 인물 노트(라우트는 EDITABLE만 받는다)
WRITABLE = EDITABLE + ("profile",)


class CanonStore(Protocol):
    async def clear(self, content_id: str) -> None: ...
    async def put(self, table: str, rows: list[dict]) -> None: ...
    async def get(self, table: str, content_id: str, chapter_from: int | None = None,
                  chapter_to: int | None = None) -> list[dict]: ...
    async def match_chunks(self, content_id: str, embedding: list[float], top_k: int,
                           max_chapter: int) -> list[dict]: ...
    async def update_character(self, content_id: str, character_id: str, fields: dict) -> bool: ...


def _chapter_col(table: str) -> str | None:
    return "chapter_no" if table in ("canon_chunks", "canon_appearances", "canon_events", "canon_chapters") else None


class PostgresCanonStore:
    def __init__(self, pool):
        self.pool = pool

    async def clear(self, content_id: str) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for t in TABLES:
                    await conn.execute(f"DELETE FROM {t} WHERE content_id = $1", content_id)

    async def put(self, table: str, rows: list[dict]) -> None:
        if not rows:
            return
        cols = COLUMNS[table]
        marks = ", ".join(f"${i + 1}::vector" if c == "embedding" else f"${i + 1}" for i, c in enumerate(cols))
        values = [tuple(_vec(r[c]) if c == "embedding" else r.get(c) for c in cols) for r in rows]
        async with self.pool.acquire() as conn:
            await conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks})", values)

    async def get(self, table, content_id, chapter_from=None, chapter_to=None):
        cols = [c for c in COLUMNS[table] if c != "embedding"]
        sql, args = f"SELECT {', '.join(cols)} FROM {table} WHERE content_id = $1", [content_id]
        col = _chapter_col(table)
        if col and chapter_from is not None:
            args.append(chapter_from)
            sql += f" AND {col} >= ${len(args)}"
        if col and chapter_to is not None:
            args.append(chapter_to)
            sql += f" AND {col} <= ${len(args)}"
        async with self.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(sql, *args)]

    async def update_character(self, content_id, character_id, fields):
        cols = [c for c in fields if c in WRITABLE]
        if not cols:
            return False
        sets = ", ".join(f"{c} = ${i + 3}" for i, c in enumerate(cols))
        async with self.pool.acquire() as conn:
            r = await conn.execute(
                f"UPDATE canon_characters SET {sets} WHERE content_id = $1 AND character_id = $2",
                content_id, character_id, *[fields[c] for c in cols])
        return r.endswith(" 1")

    async def match_chunks(self, content_id, embedding, top_k, max_chapter):
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT chapter_no, chunk_no, text, 1 - (embedding <=> $2::vector) AS similarity
                FROM canon_chunks
                WHERE content_id = $1 AND chapter_no <= $4 AND embedding IS NOT NULL
                ORDER BY embedding <=> $2::vector
                LIMIT $3
                """,
                content_id, _vec(embedding), top_k, max_chapter,
            )
        return [dict(r) for r in rows]


class SupabaseCanonStore:
    _PAGE = 1000

    def __init__(self, sb):
        self.sb = sb

    async def clear(self, content_id: str) -> None:
        for t in TABLES:
            self.sb.table(t).delete().eq("content_id", content_id).execute()

    async def put(self, table: str, rows: list[dict]) -> None:
        for i in range(0, len(rows), 500):
            self.sb.table(table).insert([{c: r.get(c) for c in COLUMNS[table]} for r in rows[i:i + 500]]).execute()

    async def get(self, table, content_id, chapter_from=None, chapter_to=None):
        cols = ",".join(c for c in COLUMNS[table] if c != "embedding")
        out, start = [], 0
        while True:
            q = self.sb.table(table).select(cols).eq("content_id", content_id)
            col = _chapter_col(table)
            if col and chapter_from is not None:
                q = q.gte(col, chapter_from)
            if col and chapter_to is not None:
                q = q.lte(col, chapter_to)
            page = q.range(start, start + self._PAGE - 1).execute().data or []
            out += page
            if len(page) < self._PAGE:
                return out
            start += self._PAGE

    async def update_character(self, content_id, character_id, fields):
        data = {c: v for c, v in fields.items() if c in WRITABLE}
        if not data:
            return False
        r = (self.sb.table("canon_characters").update(data)
             .eq("content_id", content_id).eq("character_id", character_id).execute())
        return bool(r.data)

    async def match_chunks(self, content_id, embedding, top_k, max_chapter):
        return self.sb.rpc("match_canon_chunks", {
            "query_embedding": embedding, "match_count": top_k,
            "filter_content_id": content_id, "max_chapter": max_chapter,
        }).execute().data or []


def get_canon_store() -> Optional[CanonStore]:
    from app.core.database import dsn_configured, get_pool

    pool = get_pool()
    if pool is not None:
        return PostgresCanonStore(pool)
    if dsn_configured():
        logger.error("POSTGRES_DSN set but pool is unavailable — canon store disabled")
        return None
    from app.core.supabase_client import get_supabase
    sb = get_supabase()
    return SupabaseCanonStore(sb) if sb else None


class MemoryCanonStore:
    """메모리 저장소 — 테스트와 CLI의 로컬 시험(--local)용. DB 없이 짓기 결과를 본다."""

    def __init__(self):
        self.tables: dict[str, list[dict]] = {t: [] for t in TABLES}

    async def clear(self, content_id: str) -> None:
        for t in TABLES:
            self.tables[t] = [r for r in self.tables[t] if r["content_id"] != content_id]

    async def put(self, table: str, rows: list[dict]) -> None:
        self.tables[table] += [{c: r.get(c) for c in COLUMNS[table]} for r in rows]

    async def get(self, table, content_id, chapter_from=None, chapter_to=None):
        col = _chapter_col(table)
        return [{k: v for k, v in r.items() if k != "embedding"} for r in self.tables[table]
                if r["content_id"] == content_id
                and not (col and chapter_from is not None and r[col] < chapter_from)
                and not (col and chapter_to is not None and r[col] > chapter_to)]

    async def update_character(self, content_id, character_id, fields):
        for r in self.tables["canon_characters"]:
            if r["content_id"] == content_id and r["character_id"] == character_id:
                r.update({c: v for c, v in fields.items() if c in WRITABLE})
                return True
        return False

    async def match_chunks(self, content_id, embedding, top_k, max_chapter):
        def sim(e):
            return sum(a * b for a, b in zip(e or [], embedding))
        rows = [r for r in self.tables["canon_chunks"]
                if r["content_id"] == content_id and r["chapter_no"] <= max_chapter]
        rows.sort(key=lambda r: sim(r["embedding"]), reverse=True)
        return [{"chapter_no": r["chapter_no"], "chunk_no": r["chunk_no"], "text": r["text"],
                 "similarity": sim(r["embedding"])} for r in rows[:top_k]]

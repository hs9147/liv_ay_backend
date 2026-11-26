-- 원작 도서관(canon) — 긴 원작을 회·조각·인물·사건·대목으로 나눈 추출물.
-- 원천은 GCS canon/{content_id}/source.txt 하나이고, 여기 있는 것은 전부 다시 지을 수 있다.
-- 짓기(build)는 콘텐츠 단위로 통째로 지우고 다시 넣는다. 설계: docs/canon-design.md
-- Run this in Supabase SQL Editor (GCP VM Postgres에도 그대로)

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS canon_chapters (
  content_id TEXT NOT NULL,
  chapter_no INT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  start_pos INT NOT NULL,
  end_pos INT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  arc_no INT NOT NULL DEFAULT 0,
  PRIMARY KEY (content_id, chapter_no)
);

CREATE TABLE IF NOT EXISTS canon_chunks (
  content_id TEXT NOT NULL,
  chapter_no INT NOT NULL,
  chunk_no INT NOT NULL,
  text TEXT NOT NULL,
  embedding vector(768),
  PRIMARY KEY (content_id, chapter_no, chunk_no)
);
CREATE INDEX IF NOT EXISTS idx_canon_chunks_vector ON canon_chunks
  USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

CREATE TABLE IF NOT EXISTS canon_characters (
  content_id TEXT NOT NULL,
  character_id TEXT NOT NULL,
  name TEXT NOT NULL,
  aliases TEXT[] NOT NULL DEFAULT '{}',
  faction TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  first_chapter INT NOT NULL,
  last_chapter INT NOT NULL,
  death_chapter INT,
  appearances INT NOT NULL DEFAULT 0,
  PRIMARY KEY (content_id, character_id)
);

CREATE TABLE IF NOT EXISTS canon_appearances (
  content_id TEXT NOT NULL,
  character_id TEXT NOT NULL,
  chapter_no INT NOT NULL,
  role TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (content_id, character_id, chapter_no)
);

CREATE TABLE IF NOT EXISTS canon_events (
  content_id TEXT NOT NULL,
  chapter_no INT NOT NULL,
  event_no INT NOT NULL,
  summary TEXT NOT NULL,
  characters TEXT[] NOT NULL DEFAULT '{}',
  place TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (content_id, chapter_no, event_no)
);

CREATE TABLE IF NOT EXISTS canon_arcs (
  content_id TEXT NOT NULL,
  arc_no INT NOT NULL,
  chapter_from INT NOT NULL,
  chapter_to INT NOT NULL,
  summary TEXT NOT NULL,
  PRIMARY KEY (content_id, arc_no)
);

-- 원문 조각 의미 검색. 장면 시점(max_chapter)을 넘는 회는 내놓지 않는다(스포일러 방지).
CREATE OR REPLACE FUNCTION match_canon_chunks(
  query_embedding vector(768), match_count int, filter_content_id text, max_chapter int
) RETURNS TABLE (chapter_no int, chunk_no int, text text, similarity float)
LANGUAGE sql AS $$
  SELECT c.chapter_no, c.chunk_no, c.text, 1 - (c.embedding <=> query_embedding) AS similarity
  FROM canon_chunks c
  WHERE c.content_id = filter_content_id AND c.chapter_no <= max_chapter AND c.embedding IS NOT NULL
  ORDER BY c.embedding <=> query_embedding
  LIMIT match_count;
$$;

-- 다른 테이블처럼 RLS를 켠다. 접근은 서비스 키(backend)만 한다.
ALTER TABLE canon_chapters ENABLE ROW LEVEL SECURITY;
ALTER TABLE canon_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE canon_characters ENABLE ROW LEVEL SECURITY;
ALTER TABLE canon_appearances ENABLE ROW LEVEL SECURITY;
ALTER TABLE canon_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE canon_arcs ENABLE ROW LEVEL SECURITY;

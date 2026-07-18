-- Studio v2.0: scene 원문을 Supabase에 원천 저장 (스키마 명세 v2.0 §1.1 / §2.5)
-- 씬은 Firestore studio_sources에 임베드하지 않고 여기에 둔다:
--   - 본문(text)은 최대 100KB → Firestore 1MiB/문서 한도 회피
--   - text 원천과 embedding 공존 → RAG 인덱싱이 같은 DB (backend 마이그레이션 002 중복회피 원칙)
-- 접근은 backend(studio-api) 전용. embedding 컬럼은 인덱싱 훅이 비동기로 채운다(nullable).
-- Run this in Supabase SQL Editor

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS studio_scenes (
  id BIGSERIAL PRIMARY KEY,
  source_id TEXT NOT NULL,
  scene_id TEXT NOT NULL,
  "order" DOUBLE PRECISION DEFAULT 0,
  title TEXT DEFAULT '',
  summary TEXT DEFAULT '',
  text TEXT DEFAULT '',
  character_refs JSONB DEFAULT '[]'::jsonb,
  event_ref TEXT DEFAULT '',
  event_stage_labels JSONB DEFAULT '[]'::jsonb,
  embedding vector(768),
  created_at TIMESTAMPTZ DEFAULT now(),
  updated_at TIMESTAMPTZ DEFAULT now(),
  UNIQUE (source_id, scene_id)
);

CREATE INDEX IF NOT EXISTS idx_studio_scenes_source ON studio_scenes (source_id);
CREATE INDEX IF NOT EXISTS idx_studio_scenes_vector ON studio_scenes
  USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- 소스 단위 의미 검색 (AI 생성·번역 grounding). embedding 미인덱싱 행은 제외.
CREATE OR REPLACE FUNCTION match_studio_scenes(
  query_embedding vector(768), match_count int, filter_source_id text
) RETURNS TABLE (scene_id text, text text, similarity float)
LANGUAGE sql AS $$
  SELECT ss.scene_id, ss.text,
         1 - (ss.embedding <=> query_embedding) AS similarity
  FROM studio_scenes ss
  WHERE ss.source_id = filter_source_id AND ss.embedding IS NOT NULL
  ORDER BY ss.embedding <=> query_embedding
  LIMIT match_count;
$$;

-- v3.0: Scene embedding vector table for free play mode
-- Run this in Supabase SQL Editor

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS scene_embeddings (
  id BIGSERIAL PRIMARY KEY,
  content_id TEXT NOT NULL,
  scene_id TEXT NOT NULL,
  event_id TEXT,
  event_stage FLOAT DEFAULT 0.0,
  text TEXT NOT NULL,
  embedding vector(768) NOT NULL,
  UNIQUE (content_id, scene_id)
);

CREATE INDEX IF NOT EXISTS idx_scene_emb_content ON scene_embeddings (content_id);
CREATE INDEX IF NOT EXISTS idx_scene_emb_vector ON scene_embeddings
  USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

CREATE OR REPLACE FUNCTION match_scene_embeddings(
  query_embedding vector(768), match_count int, filter_content_id text
) RETURNS TABLE (scene_id text, event_id text, text text, similarity float)
LANGUAGE sql AS $$
  SELECT se.scene_id, se.event_id, se.text,
         1 - (se.embedding <=> query_embedding) AS similarity
  FROM scene_embeddings se
  WHERE se.content_id = filter_content_id
  ORDER BY se.embedding <=> query_embedding
  LIMIT match_count;
$$;

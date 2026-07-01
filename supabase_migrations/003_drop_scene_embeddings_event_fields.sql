-- v3.1: scene_embeddings' event_id/event_stage are redundant — the caller already
-- looks up the matched scene_id in Firestore (priv_data.scenes) to resolve offset/size,
-- and that same lookup already has event_id/event_stage. Drop them from Supabase.
-- Run this in Supabase SQL Editor

CREATE OR REPLACE FUNCTION match_scene_embeddings(
  query_embedding vector(768), match_count int, filter_content_id text
) RETURNS TABLE (scene_id text, similarity float)
LANGUAGE sql AS $$
  SELECT se.scene_id,
         1 - (se.embedding <=> query_embedding) AS similarity
  FROM scene_embeddings se
  WHERE se.content_id = filter_content_id
  ORDER BY se.embedding <=> query_embedding
  LIMIT match_count;
$$;

ALTER TABLE scene_embeddings DROP COLUMN IF EXISTS event_id;
ALTER TABLE scene_embeddings DROP COLUMN IF EXISTS event_stage;

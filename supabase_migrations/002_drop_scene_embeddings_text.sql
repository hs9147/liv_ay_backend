-- v3.1: scene_embeddings no longer stores scene text — only used to look up scene_id via
-- vector similarity. The actual text is retrieved from the full context by scene offset/size.
-- Run this in Supabase SQL Editor

CREATE OR REPLACE FUNCTION match_scene_embeddings(
  query_embedding vector(768), match_count int, filter_content_id text
) RETURNS TABLE (scene_id text, event_id text, similarity float)
LANGUAGE sql AS $$
  SELECT se.scene_id, se.event_id,
         1 - (se.embedding <=> query_embedding) AS similarity
  FROM scene_embeddings se
  WHERE se.content_id = filter_content_id
  ORDER BY se.embedding <=> query_embedding
  LIMIT match_count;
$$;

ALTER TABLE scene_embeddings DROP COLUMN IF EXISTS text;

-- Studio v3.0 (노드 그래프): scene 노드 원문을 node_id로 키잉 (스키마 명세 v3.0 §1/§2.4)
-- 004(source_id/scene_id, B안 소스 모델)를 대체 — v3.0에서 scene은 1급 노드라 node_id가 키.
--   - scene 노드 메타(order/title/refs)는 Firestore studio_nodes, 본문(text/summary)+embedding은 여기.
--   - 접근은 backend(studio-api) 전용. embedding은 인덱싱 훅이 비동기로 채운다(nullable).
-- Run this in Supabase SQL Editor

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS studio_scene_nodes (
  id BIGSERIAL PRIMARY KEY,
  node_id TEXT NOT NULL UNIQUE,
  owner_uid TEXT NOT NULL,
  text TEXT DEFAULT '',
  summary TEXT DEFAULT '',
  embedding vector(768),
  updated_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_studio_scene_nodes_owner ON studio_scene_nodes (owner_uid);
CREATE INDEX IF NOT EXISTS idx_studio_scene_nodes_vector ON studio_scene_nodes
  USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- 원작자 소유 노드 대상 의미 검색 (AI 생성·번역 grounding). 미인덱싱 행 제외.
CREATE OR REPLACE FUNCTION match_studio_scene_nodes(
  query_embedding vector(768), match_count int, filter_owner_uid text
) RETURNS TABLE (node_id text, text text, similarity float)
LANGUAGE sql AS $$
  SELECT sn.node_id, sn.text,
         1 - (sn.embedding <=> query_embedding) AS similarity
  FROM studio_scene_nodes sn
  WHERE sn.owner_uid = filter_owner_uid AND sn.embedding IS NOT NULL
  ORDER BY sn.embedding <=> query_embedding
  LIMIT match_count;
$$;

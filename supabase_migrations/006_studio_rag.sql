-- Studio v3.0 §5-5: RAG 코퍼스 — world 노드의 glossary(E8)·lore_text 임베딩.
-- 씬은 studio_scene_nodes.embedding(005)에 공존하므로 여기엔 glossary/lore만.
-- 구조적 원천은 Firestore world 노드, 텍스트만 사본+임베딩 (v2.0 §1.1 중복 원칙 승계).
-- 접근은 backend 전용. 인덱싱 훅이 저장 시 upsert한다.
-- Run this in Supabase SQL Editor

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS studio_rag (
  id BIGSERIAL PRIMARY KEY,
  owner_uid TEXT NOT NULL,
  node_id TEXT NOT NULL,                -- world 노드 ID
  unit_type TEXT NOT NULL,              -- 'glossary' | 'lore'
  unit_id TEXT NOT NULL,                -- glossary 항목 id / lore는 'lore'
  text TEXT NOT NULL,
  embedding vector(768),
  updated_at TIMESTAMPTZ DEFAULT now(),
  UNIQUE (node_id, unit_type, unit_id)
);

CREATE INDEX IF NOT EXISTS idx_studio_rag_owner ON studio_rag (owner_uid);
CREATE INDEX IF NOT EXISTS idx_studio_rag_vector ON studio_rag
  USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- 원작자 코퍼스 의미 검색 (AI 생성·번역 grounding). 미인덱싱 행 제외.
CREATE OR REPLACE FUNCTION match_studio_rag(
  query_embedding vector(768), match_count int, filter_owner_uid text
) RETURNS TABLE (node_id text, unit_type text, unit_id text, text text, similarity float)
LANGUAGE sql AS $$
  SELECT sr.node_id, sr.unit_type, sr.unit_id, sr.text,
         1 - (sr.embedding <=> query_embedding) AS similarity
  FROM studio_rag sr
  WHERE sr.owner_uid = filter_owner_uid AND sr.embedding IS NOT NULL
  ORDER BY sr.embedding <=> query_embedding
  LIMIT match_count;
$$;

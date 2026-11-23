-- Studio v3.0 §E3: work 번역 레이어 본문을 Supabase로 (씬 본문 005와 같은 이유·같은 자리).
--   - `work.translations`는 {locale → {node_id → {field → text}}}였고, 번역 대상에
--     씬 본문(text/summary)이 들어간다. 즉 원문 3배가 Firestore 문서 **하나**에 쌓여
--     1MiB 한도에서 쓰기가 거부된다 — 씬 본문을 여기로 뺀 이유(004)를 번역이 되돌렸다.
--   - locale당 한 행으로 나눈다. 번역은 locale 하나씩 쓰고 익스포트는 하나씩 읽으므로
--     쓰기도 읽기도 한 행이고, locale이 늘어도 행이 자라지 않는다.
--   - Firestore에는 `translations_locales`(문자열 배열)만 남는다 — 익스포트 버튼은
--     그것만으로 그려지고, 본문은 실제로 고른 locale만 받아 간다.
--   - 접근은 backend(studio-api) 전용. 임베딩 대상이 아니다(원문만 인덱싱한다).
-- Run this in Supabase SQL Editor

CREATE TABLE IF NOT EXISTS studio_work_translations (
  id BIGSERIAL PRIMARY KEY,
  work_node_id TEXT NOT NULL,
  owner_uid TEXT NOT NULL,
  locale TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ DEFAULT now(),
  UNIQUE (work_node_id, locale)
);

CREATE INDEX IF NOT EXISTS idx_studio_work_translations_owner
  ON studio_work_translations (owner_uid);

-- 운영 적용(2026-11-23) 때 다른 studio 테이블과 같이 RLS를 켰다. 접근은 서비스 키(backend)만 한다.
ALTER TABLE studio_work_translations ENABLE ROW LEVEL SECURITY;

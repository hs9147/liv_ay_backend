-- 원작 인물 노트(기질·말투·욕구·표현·선). JSON 글. 노트가 없는 단역은 NULL.
ALTER TABLE canon_characters ADD COLUMN IF NOT EXISTS profile TEXT;

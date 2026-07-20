"""StudioRagIndexService — scene/world 임베딩 인덱싱 훅. 임베딩 생성은 mock."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.domains.studio.services.rag_index_service import StudioRagIndexService

from tests.test_studio_node_graph_service import FakeSupabase

VEC = [0.1] * 768


@pytest.fixture
def sb():
    return FakeSupabase()


def test_index_scene_fills_embedding(sb):
    sb.table("studio_scene_nodes").insert(
        {"node_id": "nd_s1", "owner_uid": "u", "text": "본문", "summary": ""}).execute()
    svc = StudioRagIndexService(sb)
    with patch("app.shared.embedding_service.generate_embedding", AsyncMock(return_value=VEC)):
        asyncio.run(svc.index_scene_node("nd_s1"))
    row = sb.table("studio_scene_nodes").select("*").eq("node_id", "nd_s1").execute().data[0]
    assert row["embedding"] == VEC


def test_index_scene_skips_empty_text(sb):
    sb.table("studio_scene_nodes").insert(
        {"node_id": "nd_s2", "owner_uid": "u", "text": "", "summary": ""}).execute()
    svc = StudioRagIndexService(sb)
    called = AsyncMock(return_value=VEC)
    with patch("app.shared.embedding_service.generate_embedding", called):
        asyncio.run(svc.index_scene_node("nd_s2"))
    called.assert_not_called()


def test_index_world_upserts_glossary_and_lore(sb):
    node = {
        "node_id": "nd_w1", "type": "world",
        "lore_text": "에테르가 흐르는 세계",
        "glossary": [
            {"id": "gl_1", "term": "에테르", "definition": "마력의 근원"},
            {"id": "gl_2", "term": "결정석", "definition": ""},  # 정의 없음 → 제외
        ],
    }
    svc = StudioRagIndexService(sb)
    with patch("app.shared.embedding_service.generate_embeddings",
               AsyncMock(return_value=[VEC, VEC])):
        asyncio.run(svc.index_world_node("u1", node))
    rows = sb.table("studio_rag").select("*").eq("node_id", "nd_w1").execute().data
    by_unit = {(r["unit_type"], r["unit_id"]): r for r in rows}
    assert ("lore", "lore") in by_unit and ("glossary", "gl_1") in by_unit
    assert ("glossary", "gl_2") not in by_unit
    assert by_unit[("glossary", "gl_1")]["text"] == "에테르: 마력의 근원"
    assert all(r["owner_uid"] == "u1" for r in rows)


def test_index_world_reindex_removes_stale_units(sb):
    svc = StudioRagIndexService(sb)
    node1 = {"node_id": "nd_w2", "glossary": [{"id": "gl_a", "term": "A", "definition": "a"}]}
    with patch("app.shared.embedding_service.generate_embeddings", AsyncMock(return_value=[VEC])):
        asyncio.run(svc.index_world_node("u1", node1))
    # 용어 삭제 후 재인덱싱 → 기존 행 정리
    node2 = {"node_id": "nd_w2", "glossary": []}
    asyncio.run(svc.index_world_node("u1", node2))
    assert sb.table("studio_rag").select("*").eq("node_id", "nd_w2").execute().data == []


def test_no_supabase_is_noop():
    svc = StudioRagIndexService(sb=False)  # 명시적 falsy — get_supabase() None 케이스
    svc.sb = None
    asyncio.run(svc.index_scene_node("nd_x"))  # 예외 없이 통과하면 OK
    asyncio.run(svc.index_world_node("u", {"node_id": "nd_x"}))

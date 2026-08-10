"""벡터 저장소 선택과 두 구현의 동등성.

지키는 성질: **설정 실수가 다른 저장소로 조용히 새지 않는다.** DSN을 넣었는데
연결이 안 되면 Supabase로 폴백하지 않는다 — 폴백하면 임베딩이 두 곳에 갈려
검색 결과가 조용히 비어 간다.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.shared.vector_store import (
    PostgresVectorStore, SupabaseVectorStore, _vec, get_vector_store,
)


def _pool(fetch_result=None):
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.executemany = AsyncMock()
    conn.fetch = AsyncMock(return_value=fetch_result or [])
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=conn)
    ctx.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=ctx)
    return pool, conn


# ── 저장소 선택 ───────────────────────────────────────────────

class TestSelection:
    def test_dsn_present_uses_postgres(self):
        pool, _ = _pool()
        with patch("app.core.database.get_pool", return_value=pool):
            assert isinstance(get_vector_store(), PostgresVectorStore)

    def test_no_dsn_falls_back_to_supabase(self):
        with patch("app.core.database.get_pool", return_value=None), \
             patch("app.core.database.dsn_configured", return_value=False), \
             patch("app.core.supabase_client.get_supabase", return_value=MagicMock()):
            assert isinstance(get_vector_store(), SupabaseVectorStore)

    def test_dsn_set_but_pool_dead_does_not_fall_back(self):
        """폴백하면 임베딩이 Postgres와 Supabase로 갈린다. 차라리 비활성이 낫다."""
        sb = MagicMock()
        with patch("app.core.database.get_pool", return_value=None), \
             patch("app.core.database.dsn_configured", return_value=True), \
             patch("app.core.supabase_client.get_supabase", return_value=sb):
            assert get_vector_store() is None

    def test_nothing_configured_returns_none(self):
        with patch("app.core.database.get_pool", return_value=None), \
             patch("app.core.database.dsn_configured", return_value=False), \
             patch("app.core.supabase_client.get_supabase", return_value=None):
            assert get_vector_store() is None


# ── pgvector 리터럴 ───────────────────────────────────────────

class TestVectorLiteral:
    def test_formats_as_pgvector_literal(self):
        assert _vec([0.1, -0.2, 3.0]) == "[0.1,-0.2,3.0]"

    @pytest.mark.parametrize("empty", [None, []])
    def test_empty_becomes_null(self, empty):
        assert _vec(empty) is None


# ── Postgres 구현 ─────────────────────────────────────────────

class TestPostgresStore:
    @pytest.mark.asyncio
    async def test_upsert_uses_on_conflict_not_plain_insert(self):
        """재인덱싱이 UNIQUE(content_id, scene_id)에 걸려 죽으면 안 된다."""
        pool, conn = _pool()
        n = await PostgresVectorStore(pool).upsert_scene_embeddings(
            [{"content_id": "c1", "scene_id": "s1", "embedding": [0.1, 0.2]}]
        )
        sql = conn.executemany.call_args[0][0]
        assert "ON CONFLICT (content_id, scene_id)" in sql
        assert "DO UPDATE SET embedding" in sql
        assert n == 1

    @pytest.mark.asyncio
    async def test_upsert_of_nothing_touches_no_connection(self):
        pool, _ = _pool()
        assert await PostgresVectorStore(pool).upsert_scene_embeddings([]) == 0
        pool.acquire.assert_not_called()

    @pytest.mark.asyncio
    async def test_embedding_is_cast_to_vector(self):
        """asyncpg는 vector 타입을 모른다. ::vector 캐스팅이 빠지면 런타임 오류."""
        pool, conn = _pool()
        await PostgresVectorStore(pool).upsert_scene_embeddings(
            [{"content_id": "c1", "scene_id": "s1", "embedding": [0.5]}]
        )
        assert "$3::vector" in conn.executemany.call_args[0][0]
        assert conn.executemany.call_args[0][1][0][2] == "[0.5]"

    @pytest.mark.asyncio
    async def test_delete_is_scoped_to_content(self):
        pool, conn = _pool()
        await PostgresVectorStore(pool).delete_scene_embeddings("c1")
        sql, arg = conn.execute.call_args[0]
        assert "WHERE content_id = $1" in sql and arg == "c1"

    @pytest.mark.asyncio
    async def test_match_returns_same_shape_as_the_rpc(self):
        """migration 003의 match_scene_embeddings는 (scene_id, similarity)를 준다.
        호출부가 s.get("scene_id")로 읽으므로 키가 같아야 한다."""
        pool, conn = _pool([{"scene_id": "s1", "similarity": 0.87}])
        rows = await PostgresVectorStore(pool).match_scene_embeddings("c1", [0.1], 3)
        assert rows == [{"scene_id": "s1", "similarity": 0.87}]
        sql = conn.fetch.call_args[0][0]
        assert "1 - (embedding <=> $2::vector) AS similarity" in sql
        assert "ORDER BY embedding <=> $2::vector" in sql  # 코사인 거리 오름차순
        assert "WHERE content_id = $1" in sql

    @pytest.mark.asyncio
    async def test_match_passes_top_k_as_limit(self):
        pool, conn = _pool()
        await PostgresVectorStore(pool).match_scene_embeddings("c1", [0.1], 7)
        assert conn.fetch.call_args[0][3] == 7


# ── Supabase 구현 (기존 동작 보존) ────────────────────────────

class TestSupabaseStore:
    def _sb(self, data=None):
        sb = MagicMock()
        sb.table.return_value.upsert.return_value.execute.return_value.data = data or []
        sb.rpc.return_value.execute.return_value.data = data or []
        return sb

    @pytest.mark.asyncio
    async def test_upsert_keeps_on_conflict_argument(self):
        sb = self._sb([{"id": 1}])
        n = await SupabaseVectorStore(sb).upsert_scene_embeddings([{"content_id": "c1"}])
        assert sb.table.return_value.upsert.call_args.kwargs["on_conflict"] == "content_id,scene_id"
        assert n == 1

    @pytest.mark.asyncio
    async def test_match_calls_the_rpc_with_same_params(self):
        sb = self._sb([{"scene_id": "s1"}])
        rows = await SupabaseVectorStore(sb).match_scene_embeddings("c1", [0.1], 3)
        name, params = sb.rpc.call_args[0]
        assert name == "match_scene_embeddings"
        assert params == {
            "query_embedding": [0.1], "match_count": 3, "filter_content_id": "c1",
        }
        assert rows == [{"scene_id": "s1"}]

    @pytest.mark.asyncio
    async def test_match_none_data_becomes_empty_list(self):
        sb = MagicMock()
        sb.rpc.return_value.execute.return_value.data = None
        assert await SupabaseVectorStore(sb).match_scene_embeddings("c1", [0.1], 3) == []


# ── 두 구현이 같은 계약을 만족하는지 ──────────────────────────

def test_both_implementations_cover_the_port():
    from app.shared.vector_store import VectorStore
    ops = [m for m in dir(VectorStore) if not m.startswith("_")]
    assert ops, "포트에 연산이 없다"
    for impl in (SupabaseVectorStore, PostgresVectorStore):
        missing = [m for m in ops if not hasattr(impl, m)]
        assert not missing, f"{impl.__name__}에 없는 연산: {missing}"


# ── 계측 판별자 ───────────────────────────────────────────────

class TestRagFields:
    """phaseMs.rag 하나로는 두 경로가 섞여 저장소 비교가 성립하지 않는다.
    첫 수집분(p50 183ms)이 전부 이벤트 경로였는데 로그로는 알 수 없었다."""

    def test_event_mode_has_no_store_field(self):
        from app.domains.game.services.game_service import rag_fields
        assert rag_fields(False) == {"ragMode": "event"}

    def test_vector_mode_records_the_backend(self):
        from app.domains.game.services.game_service import rag_fields
        pool, _ = _pool()
        with patch("app.core.database.get_pool", return_value=pool):
            assert rag_fields(True) == {"ragMode": "vector", "vectorStore": "postgres"}

    def test_vector_mode_on_supabase(self):
        from app.domains.game.services.game_service import rag_fields
        with patch("app.core.database.get_pool", return_value=None), \
             patch("app.core.database.dsn_configured", return_value=False), \
             patch("app.core.supabase_client.get_supabase", return_value=MagicMock()):
            assert rag_fields(True)["vectorStore"] == "supabase"

    def test_misconfiguration_is_visible_in_the_log(self):
        """DSN은 있는데 풀이 없으면 검색이 조용히 빈다. 로그에 드러나야 한다."""
        from app.domains.game.services.game_service import rag_fields
        with patch("app.core.database.get_pool", return_value=None), \
             patch("app.core.database.dsn_configured", return_value=True):
            assert rag_fields(True)["vectorStore"] == "unavailable"


def test_every_turn_log_carries_ragmode():
    """턴 계측 로그 네 곳(싱글 + 멀티 async/sync/solo)이 모두 판별자를 실어야
    경로별로 갈라 볼 수 있다. 한 곳이라도 빠지면 그 경로만 집계에서 샌다."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "app" / "domains" / "game" / "services"
    src = (root / "game_service.py").read_text() + (root / "party_service.py").read_text()
    emitters = re.findall(r'"turnMode": "(?:single|multi)"', src)
    assert len(emitters) == 4, f"턴 계측 로그가 4곳이 아니다: {len(emitters)}"
    assert src.count("rag_fields(") == 5, "로그 4곳 + 정의 1곳이어야 한다"

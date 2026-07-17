import pytest
from unittest.mock import MagicMock
from app.domains.content.routes.content import _cleanup_episode_rag
import logging

@pytest.mark.asyncio
async def test_cleanup_episode_rag_success(mocker):
    # Mock Firestore
    mock_db = MagicMock()
    mock_batch = MagicMock()
    mock_db.batch.return_value = mock_batch

    mock_doc1 = MagicMock()
    mock_doc2 = MagicMock()

    mock_scenes_col = MagicMock()
    mock_where1 = MagicMock()
    mock_where2 = MagicMock()

    mock_db.collection.return_value.document.return_value.collection.return_value = mock_scenes_col
    mock_scenes_col.where.return_value = mock_where1
    mock_where1.where.return_value = mock_where2

    mock_where2.stream.return_value = [mock_doc1, mock_doc2]

    mocker.patch("app.domains.content.routes.content.get_db", return_value=mock_db)

    # Mock Supabase
    mock_sb = MagicMock()
    mock_rpc = MagicMock()
    mock_sb.rpc.return_value = mock_rpc
    mock_rpc.execute = MagicMock()

    mocker.patch("app.core.supabase_client.get_supabase", return_value=mock_sb)

    # Call
    await _cleanup_episode_rag("content_123", "ep_456")

    # Assert Firestore
    mock_db.collection.assert_called_with("scene_chunks")
    mock_db.collection().document.assert_called_with("content_123")
    mock_db.collection().document().collection.assert_called_with("scenes")

    mock_scenes_col.where.assert_called_with("scene_id", ">=", "ep_456_s")
    mock_where1.where.assert_called_with("scene_id", "<=", "ep_456_s\uffff")

    assert mock_batch.delete.call_count == 2
    mock_batch.commit.assert_called_once()

    # Assert Supabase RPC
    mock_sb.rpc.assert_called_with(
        "delete_episode_scene_embeddings",
        {"p_content_id": "content_123", "p_episode_id_prefix": "ep_456_s%"}
    )
    mock_rpc.execute.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_episode_rag_exception_handling(mocker, caplog):
    # Use caplog to test logging
    caplog.set_level(logging.WARNING)

    mocker.patch("app.domains.content.routes.content.get_db", side_effect=Exception("Firestore Error"))

    mock_sb = MagicMock()
    mock_sb.rpc.side_effect = Exception("Supabase Error")
    mocker.patch("app.core.supabase_client.get_supabase", return_value=mock_sb)

    await _cleanup_episode_rag("content_123", "ep_456")

    # Verify that the logs were emitted using caplog
    assert any("Episode RAG cleanup failed: Firestore Error" in record.message for record in caplog.records)
    assert any("Episode embedding cleanup failed: Supabase Error" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_cleanup_episode_rag_empty_firestore(mocker):
    # Test scenario where firestore query returns no documents
    mock_db = MagicMock()
    mock_batch = MagicMock()
    mock_db.batch.return_value = mock_batch

    mock_scenes_col = MagicMock()
    mock_where1 = MagicMock()
    mock_where2 = MagicMock()

    mock_db.collection.return_value.document.return_value.collection.return_value = mock_scenes_col
    mock_scenes_col.where.return_value = mock_where1
    mock_where1.where.return_value = mock_where2

    # Return empty list instead of documents
    mock_where2.stream.return_value = []

    mocker.patch("app.domains.content.routes.content.get_db", return_value=mock_db)

    # Mock supabase to avoid exceptions in second part
    mock_sb = MagicMock()
    mocker.patch("app.core.supabase_client.get_supabase", return_value=mock_sb)

    await _cleanup_episode_rag("content_123", "ep_456")

    # Assert that batch.commit() was NOT called since count is 0
    mock_batch.commit.assert_not_called()
    mock_batch.delete.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_episode_rag_no_supabase(mocker, caplog):
    # Test scenario where get_supabase() returns None
    caplog.set_level(logging.WARNING)

    mock_db = MagicMock()
    mocker.patch("app.domains.content.routes.content.get_db", return_value=mock_db)

    # get_supabase returns None
    mocker.patch("app.core.supabase_client.get_supabase", return_value=None)

    # Should run successfully without trying to call table() on None
    await _cleanup_episode_rag("content_123", "ep_456")

    # Assert logger wasn't called for Supabase error
    for record in caplog.records:
        assert "Episode embedding cleanup failed" not in record.message


def test_is_complete_hangul_query():
    from app.domains.content.routes.content import _is_complete_hangul_query
    assert _is_complete_hangul_query("안녕") is True
    assert _is_complete_hangul_query("안녕 하세요") is True
    assert _is_complete_hangul_query("안ㄴ") is False
    assert _is_complete_hangul_query("안녕ㅎ") is False
    assert _is_complete_hangul_query("ㄱ") is False
    assert _is_complete_hangul_query("ㅏ") is False
    assert _is_complete_hangul_query("hello") is True
    assert _is_complete_hangul_query("강") is True
    assert _is_complete_hangul_query("강ㅂ") is False


def test_record_search_query_complete(mocker):
    from app.domains.content.routes.content import _record_search_query
    
    mock_db = MagicMock()
    mock_counts_ref = MagicMock()
    mock_trending_ref = MagicMock()
    
    def document_side_effect(name):
        if name == "search_counts":
            return mock_counts_ref
        elif name == "trending_queries":
            return mock_trending_ref
        return MagicMock()
        
    mock_db.collection.return_value.document.side_effect = document_side_effect
    
    mock_counts_doc = MagicMock()
    mock_counts_doc.exists = True
    mock_counts_doc.to_dict.return_value = {"안녕": 5}
    mock_counts_ref.get.return_value = mock_counts_doc
    
    _record_search_query("안녕", mock_db)
    
    mock_counts_ref.set.assert_called_once()
    mock_trending_ref.set.assert_called_once_with({"queries": ["안녕"]})


def test_record_search_query_incomplete(mocker):
    from app.domains.content.routes.content import _record_search_query
    
    mock_db = MagicMock()
    
    _record_search_query("안녕ㅎ", mock_db)
    
    mock_db.collection.assert_not_called()

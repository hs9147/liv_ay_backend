import pytest
from unittest.mock import MagicMock
from app.routes.content import _record_search_query
from google.cloud.firestore import Increment

def test_record_search_query_basic():
    """Test basic search query tracking and trending queries generation."""
    # Setup mock DB
    mock_db = MagicMock()

    # Mock search_counts ref
    mock_counts_ref = MagicMock()
    mock_counts_doc = MagicMock()
    mock_counts_doc.exists = True
    mock_counts_doc.to_dict.return_value = {
        "apple": 5,
        "banana": 10,
        "test_query": 1,
    }
    mock_counts_ref.get.return_value = mock_counts_doc

    # Mock trending_queries ref
    mock_trending_ref = MagicMock()

    def mock_document(name):
        if name == "search_counts":
            return mock_counts_ref
        elif name == "trending_queries":
            return mock_trending_ref
        return MagicMock()

    mock_meta_collection = MagicMock()
    mock_meta_collection.document.side_effect = mock_document

    def mock_collection(name):
        if name == "meta":
            return mock_meta_collection
        return MagicMock()

    mock_db.collection.side_effect = mock_collection

    # Execute
    _record_search_query("test_query", mock_db)

    # Assert search_counts incremented
    # Check that Increment(1) is passed
    args, kwargs = mock_counts_ref.set.call_args
    assert "test_query" in args[0]
    # Check if the value is an Increment object with value 1
    assert isinstance(args[0]["test_query"], Increment)
    assert args[0]["test_query"].value == 1
    assert kwargs.get("merge") is True

    # Assert trending_queries updated with sorted keys
    mock_trending_ref.set.assert_called_once_with({
        "queries": ["banana", "apple", "test_query"]
    })

def test_record_search_query_truncation():
    """Test that trending queries are truncated to top 100."""
    # Setup mock DB
    mock_db = MagicMock()

    # Mock search_counts ref
    mock_counts_ref = MagicMock()
    mock_counts_doc = MagicMock()
    mock_counts_doc.exists = True

    # Generate 150 mock queries
    mock_data = {f"query_{i}": i for i in range(150)}
    mock_counts_doc.to_dict.return_value = mock_data
    mock_counts_ref.get.return_value = mock_counts_doc

    # Mock trending_queries ref
    mock_trending_ref = MagicMock()

    def mock_document(name):
        if name == "search_counts":
            return mock_counts_ref
        elif name == "trending_queries":
            return mock_trending_ref
        return MagicMock()

    mock_meta_collection = MagicMock()
    mock_meta_collection.document.side_effect = mock_document

    def mock_collection(name):
        if name == "meta":
            return mock_meta_collection
        return MagicMock()

    mock_db.collection.side_effect = mock_collection

    # Execute
    _record_search_query("new_query", mock_db)

    # Assert trending_queries truncated to 100
    args, kwargs = mock_trending_ref.set.call_args
    queries = args[0]["queries"]
    assert len(queries) == 100
    # Top query should be query_149 since it has the highest count (149)
    assert queries[0] == "query_149"
    assert queries[99] == "query_50"

def test_record_search_query_empty_doc():
    """Test when the search_counts document does not exist yet."""
    # Setup mock DB
    mock_db = MagicMock()

    # Mock search_counts ref
    mock_counts_ref = MagicMock()
    mock_counts_doc = MagicMock()
    mock_counts_doc.exists = False
    mock_counts_ref.get.return_value = mock_counts_doc

    # Mock trending_queries ref
    mock_trending_ref = MagicMock()

    def mock_document(name):
        if name == "search_counts":
            return mock_counts_ref
        elif name == "trending_queries":
            return mock_trending_ref
        return MagicMock()

    mock_meta_collection = MagicMock()
    mock_meta_collection.document.side_effect = mock_document

    def mock_collection(name):
        if name == "meta":
            return mock_meta_collection
        return MagicMock()

    mock_db.collection.side_effect = mock_collection

    # Execute
    _record_search_query("test_query", mock_db)

    # Assert search_counts incremented
    mock_counts_ref.set.assert_called_once()

    # Since exists is False, it shouldn't update trending queries
    mock_trending_ref.set.assert_not_called()

def test_record_search_query_null_dict():
    """Test when the search_counts doc exists but to_dict() returns None."""
    # Setup mock DB
    mock_db = MagicMock()

    # Mock search_counts ref
    mock_counts_ref = MagicMock()
    mock_counts_doc = MagicMock()
    mock_counts_doc.exists = True
    mock_counts_doc.to_dict.return_value = None
    mock_counts_ref.get.return_value = mock_counts_doc

    # Mock trending_queries ref
    mock_trending_ref = MagicMock()

    def mock_document(name):
        if name == "search_counts":
            return mock_counts_ref
        elif name == "trending_queries":
            return mock_trending_ref
        return MagicMock()

    mock_meta_collection = MagicMock()
    mock_meta_collection.document.side_effect = mock_document

    def mock_collection(name):
        if name == "meta":
            return mock_meta_collection
        return MagicMock()

    mock_db.collection.side_effect = mock_collection

    # Execute
    _record_search_query("test_query", mock_db)

    # Assert trending_queries updated with empty list
    mock_trending_ref.set.assert_called_once_with({"queries": []})

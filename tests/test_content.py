import pytest
from unittest.mock import MagicMock
import logging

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

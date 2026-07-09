from unittest.mock import MagicMock, patch
from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

def test_apply_and_clear_character_closeup_media():
    # Firestore DB 모킹
    with patch("app.routes.media.get_db") as mock_get_db, \
         patch("app.routes.media.get_current_user") as mock_user:
        
        mock_db = MagicMock()
        mock_get_db.return_value = mock_db
        
        mock_auth_user = MagicMock()
        mock_auth_user.uid = "test_user_123"
        mock_user.return_value = mock_auth_user
        
        # 1. 미디어 모킹 (타입: character_closeup)
        media_doc = MagicMock()
        media_doc.exists = True
        media_doc.to_dict.return_value = {
            "uid": "test_user_123",
            "type": "character_closeup",
            "url": "https://example.com/closeup.webp",
            "content_id": "content_abc",
            "character_id": "char_001",
        }
        mock_db.collection.return_value.document.return_value.get.side_effect = lambda: media_doc
        
        # 2. 콘텐츠 및 캐릭터 모킹
        pub_doc = MagicMock()
        pub_doc.exists = True
        pub_doc.to_dict.return_value = {
            "author_uid": "test_user_123",
            "title": "Test Title",
        }
        
        priv_doc = MagicMock()
        priv_doc.exists = True
        priv_doc.to_dict.return_value = {
            "characters": [
                {
                    "character_id": "char_001",
                    "name": "Hero",
                    "static": {
                        "base_image_url": "https://example.com/full.webp",
                        "closeup_image_url": "",
                    }
                }
            ]
        }
        
        # document('id').get() 호출 시 반환값들 설정
        def doc_get_mock(doc_id):
            mock_doc = MagicMock()
            if doc_id == "media_id_123":
                return media_doc
            elif doc_id == "content_abc":
                # contents_public 과 contents_private 구분
                return pub_doc
            return mock_doc
            
        mock_db.collection.return_value.document.side_effect = doc_get_mock
        mock_db.collection.return_value.document.return_value.get.side_effect = None
        
        # contents_private 문서 리턴
        mock_db.collection.return_value.document.return_value = priv_doc
        priv_doc.get.return_value = priv_doc
        
        # API 호출 - 적용 (Apply closeup)
        response_apply = client.post(
            "/api/v1/media/media_id_123/apply",
            json={"content_id": "content_abc", "target": "character_closeup", "character_id": "char_001"}
        )
        assert response_apply.status_code == 200
        res_data = response_apply.json()
        assert res_data["type"] == "character_closeup"
        assert res_data["url"] == "https://example.com/closeup.webp"
        
        # API 호출 - 초기화 (Clear closeup)
        response_clear = client.post(
            "/api/v1/media/clear",
            json={"content_id": "content_abc", "target": "character_closeup", "character_id": "char_001"}
        )
        assert response_clear.status_code == 200
        res_clear = response_clear.json()
        assert res_clear["target"] == "character_closeup"
        assert res_clear["url"] == ""

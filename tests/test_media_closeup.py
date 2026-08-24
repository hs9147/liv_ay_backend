from unittest.mock import MagicMock, patch
from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient

from app.entrypoints.media_api import app  # media 라우트는 media-api가 가진다

client = TestClient(app)

def test_apply_and_clear_character_closeup_media():
    # Firestore DB 모킹
    with patch("app.domains.media.routes.media.get_db") as mock_get_db:
        mock_db = MagicMock()
        mock_get_db.return_value = mock_db
        
        mock_auth_user = MagicMock()
        mock_auth_user.uid = "test_user_123"
        
        from app.core.dependencies import get_current_user
        app.dependency_overrides[get_current_user] = lambda: mock_auth_user
        
        try:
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
            
            # 컬렉션 및 문서 경로 모킹 설정
            def collection_side_effect(collection_name):
                mock_col = MagicMock()
                def document_side_effect(doc_id):
                    mock_doc = MagicMock()
                    if collection_name == "media_library" and doc_id == "media_id_123":
                        mock_doc.get.return_value = media_doc
                    elif collection_name == "contents_public" and doc_id == "content_abc":
                        mock_doc.get.return_value = pub_doc
                    elif collection_name == "contents_private" and doc_id == "content_abc":
                        mock_doc.get.return_value = priv_doc
                    return mock_doc
                mock_col.document.side_effect = document_side_effect
                return mock_col
                
            mock_db.collection.side_effect = collection_side_effect
            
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
        finally:
            app.dependency_overrides.pop(get_current_user, None)

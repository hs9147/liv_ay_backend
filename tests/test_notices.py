from unittest.mock import MagicMock, patch
from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

def test_get_notices_memory_sorting():
    # Firestore DB 모킹
    with patch("app.routes.support.get_db") as mock_get_db:
        mock_db = MagicMock()
        mock_get_db.return_value = mock_db
        
        # 가짜 공지사항 문서 3개 생성
        # 1. Pinned=False, Created=2026-07-09 (최신)
        # 2. Pinned=True, Created=2026-07-08 (고정됨)
        # 3. Pinned=False, Created=2026-07-07 (과거)
        # 정렬 순서 기대값: Pinned=True (2) -> Pinned=False 최신 (1) -> Pinned=False 과거 (3)
        doc1 = MagicMock()
        doc1.to_dict.return_value = {
            "notice_id": "notice_1",
            "title": "New Notice",
            "content": "<p>Content</p>",
            "is_pinned": False,
            "created_at": datetime(2026, 7, 9, 12, 0, 0, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 7, 9, 12, 0, 0, tzinfo=timezone.utc),
        }
        
        doc2 = MagicMock()
        doc2.to_dict.return_value = {
            "notice_id": "notice_2",
            "title": "Important Pinned Notice",
            "content": "<p>Pinned Content</p>",
            "is_pinned": True,
            "created_at": datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc),
        }
        
        doc3 = MagicMock()
        doc3.to_dict.return_value = {
            "notice_id": "notice_3",
            "title": "Old Notice",
            "content": "<p>Old Content</p>",
            "is_pinned": False,
            "created_at": datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 7, 7, 12, 0, 0, tzinfo=timezone.utc),
        }
        
        mock_db.collection.return_value.stream.return_value = [doc1, doc2, doc3]
        
        # 1. 목록 조회 테스트
        response = client.get("/api/v1/support/notices")
        assert response.status_code == 200
        res_data = response.json()
        items = res_data["items"]
        assert len(items) == 3
        # 정렬 순서 검증
        assert items[0]["notice_id"] == "notice_2"  # Pinned 우선
        assert items[1]["notice_id"] == "notice_1"  # Pinned 제외 최신 우선
        assert items[2]["notice_id"] == "notice_3"  # 가장 오래됨
        
        # 2. 최신 공지 1개 조회 테스트
        response_latest = client.get("/api/v1/support/notices/latest")
        assert response_latest.status_code == 200
        latest_res = response_latest.json()
        assert latest_res["notice"]["notice_id"] == "notice_2"

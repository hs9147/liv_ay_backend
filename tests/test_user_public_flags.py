from unittest.mock import MagicMock, patch
from datetime import datetime
import pytest

from app.services.user_service import UserService


def test_get_user_public_with_new_flags():
    # UserService 객체 생성
    # Firestore Client와 auth는 mock으로 패치
    with patch("app.services.user_service.Client") as mock_client:
        mock_db = MagicMock()
        svc = UserService(mock_db)
        
        # get_user_profile 모킹
        last_attendance_time = datetime(2026, 7, 9, 12, 0, 0)
        fake_profile = {
            "uid": "user_123",
            "nickname": "test_user",
            "credits": {"coin": 100, "gem": 5},
            "subscription": {"plan": "free"},
            "creator_grade": {"grade": "player"},
            "daily_status": {"last_daily_coin": last_attendance_time},
            "reward_flags": {
                "first_content_posted": True,
                # has_achieved_90_score가 None(구버전 유저)일 때 Lazy Migration 유발
                "has_achieved_90_score": None
            }
        }
        
        svc.get_user_profile = MagicMock(return_value=fake_profile)
        
        # Lazy Migration을 위한 Firestore 쿼리 모킹
        mock_contents_col = MagicMock()
        mock_query = MagicMock()
        mock_limit = MagicMock()
        
        mock_db.collection.return_value = mock_contents_col
        mock_contents_col.where.return_value = mock_query
        mock_query.where.return_value = mock_query
        mock_query.limit.return_value = mock_limit
        
        # 기대작 90점 보상이 지급된 콘텐츠가 1개 존재한다고 모킹
        mock_limit.get.return_value = [MagicMock()]
        
        # _user_ref 모킹
        mock_user_ref = MagicMock()
        svc._user_ref = MagicMock(return_value=mock_user_ref)
        
        # 실행
        res = svc.get_user_public("user_123")
        
        # 검증
        assert res["last_attendance_at"] == "2026-07-09T12:00:00"
        assert res["has_achieved_90_score"] is True
        
        # DB에 캐시 업데이트가 호출되었는지 검증
        mock_user_ref.update.assert_called_once_with({"reward_flags.has_achieved_90_score": True})

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def mock_db():
    db = MagicMock()
    db.transaction.return_value = MagicMock()
    return db


def make_user_snap(
    coin: int = 100,
    gem: int = 5,
    last_daily_coin: datetime | None = None,
    ad_watch_count: int = 0,
    last_ad_watch_date: str = "",
    is_reward_eligible: bool = True,
) -> MagicMock:
    snap = MagicMock()
    snap.exists = True
    snap.to_dict.return_value = {
        "credits": {"coin": coin, "gem": gem},
        "daily_status": {
            "last_daily_coin": last_daily_coin,
            "last_ad_watch_date": last_ad_watch_date,
            "ad_watch_count": ad_watch_count,
        },
        "reward_flags": {
            "phone_verified": False,
            "first_content_posted": False,
        },
        "is_reward_eligible": is_reward_eligible,
        "updated_at": datetime.now(timezone.utc),
    }
    return snap

"""RequestType이 늘어날 때 COST_KRW / TIER_DAILY_LIMITS / _COUNT_FIELD /
DailyUsage 필드 매핑이 빠지지 않도록 강제하는 불변식 테스트.

이번에 SCENE_VIDEO_GEN·BGM_GEN을 추가하면서 이 중 하나라도 누락되면
런타임 KeyError(check_and_increment)나 예산/대시보드 누락이 발생한다.
"""
from app.models.monitor import (
    RequestType, COST_KRW, TIER_DAILY_LIMITS, DailyUsage,
)
from app.services.monitor_service import _COUNT_FIELD


def test_every_request_type_has_cost():
    missing = [rt for rt in RequestType if rt not in COST_KRW]
    assert not missing, f"COST_KRW 누락: {missing}"


def test_every_request_type_has_count_field():
    missing = [rt for rt in RequestType if rt not in _COUNT_FIELD]
    assert not missing, f"_COUNT_FIELD 누락: {missing}"


def test_every_tier_covers_every_request_type():
    for tier, limits in TIER_DAILY_LIMITS.items():
        missing = [rt for rt in RequestType if rt not in limits]
        assert not missing, f"TIER_DAILY_LIMITS[{tier}] 누락: {missing}"


def test_count_fields_exist_on_daily_usage_model():
    fields = set(DailyUsage.model_fields)
    missing = [f for f in _COUNT_FIELD.values() if f not in fields]
    assert not missing, f"DailyUsage 필드 누락: {missing}"


def test_new_types_present():
    # 이번 항목1에서 추가한 타입이 실제로 존재하는지 회귀 방지
    assert RequestType.SCENE_VIDEO_GEN in COST_KRW
    assert RequestType.BGM_GEN in COST_KRW

"""미션 카탈로그 — missions.json이 미션 구성(ID·목표·보상)의 단일 소스다.

- daily: KST 자정 리셋 (출석·플레이·광고). 출석/플레이는 전용 엔드포인트로 수령.
- tutorial: 기능별 첫 사용 미션 (계정당 1회). 완료는 각 기능 성공 지점에서
  기록되고, 보상은 POST /auth/missions/{id}/claim 으로 수령한다.
- achievement: 달성 미션 (계정당 1회, 이벤트 시점 자동 지급 — 상태만 노출).

일일·달성 미션의 지급액은 credit_engine 상수가 실제 지급을 결정하므로,
tests/test_missions.py 의 카탈로그 정합성 테스트가 JSON과 상수의 불일치를 막는다.
"""
import json
from functools import lru_cache
from pathlib import Path

_CATALOG_PATH = Path(__file__).parent / "missions.json"


@lru_cache(maxsize=1)
def load_catalog() -> dict:
    with open(_CATALOG_PATH, encoding="utf-8") as f:
        return json.load(f)


def tutorial_mission(mission_id: str) -> dict | None:
    """튜토리얼 미션 정의 반환 (없으면 None)."""
    return next(
        (m for m in load_catalog()["tutorial"] if m["id"] == mission_id), None,
    )

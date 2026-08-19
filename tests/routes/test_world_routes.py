"""모든 world 라우트는 게이트를 건다 (studio NFR-8 열거 안전망의 world판).

지금 `require_world_actor`는 인증만 확인하지만, 세계 소유·위임 판정이 붙는 자리다.
게이트 없이 라우트가 추가되면 여기서 잡아 — 나중에 판정을 채울 때 빠뜨리지 않는다.
"""
from fastapi.routing import APIRoute

from app.core.dependencies import get_admin_user
from app.domains.world.deps import require_world_actor, require_world_operator
from app.entrypoints.world_api import app

# 운영 게이트는 더 강하다(관리자) — 열거 안전망은 둘 중 하나면 통과로 본다.
_GATES = {require_world_actor, require_world_operator}


def _world_routes():
    return [r for r in app.routes
            if isinstance(r, APIRoute) and r.path.startswith("/api/v1/world")]


def test_world_routes_exist():
    assert _world_routes(), "world 라우트가 하나도 마운트되지 않음"


def test_every_world_route_is_gated():
    ungated = []
    for r in _world_routes():
        gate_calls = {d.call for d in r.dependant.dependencies}
        if not (gate_calls & _GATES):
            ungated.append((sorted(r.methods), r.path))
    assert not ungated, f"게이트 없는 world 라우트: {ungated}"


def test_maintenance_is_admin_gated():
    """하역 후보 조회는 **전체 세계**를 훑는다 — 플레이어 게이트로는 부족하다.

    남의 세계 목록·소유자·활동 시각이 그대로 나가므로 `require_world_actor`만 걸려
    있으면 인증된 아무나 전수 조회를 할 수 있다.
    """
    routes = [r for r in _world_routes() if r.path.startswith("/api/v1/world/maintenance")]
    assert routes, "maintenance 라우트가 마운트되지 않음"
    for r in routes:
        calls = _all_dependency_calls(r.dependant)
        assert require_world_operator in calls, (sorted(r.methods), r.path)
        # 이름만 보면 게이트가 속을 갈아 끼워도 통과한다 — **실제로 관리자를 요구하는지**
        # 하위 의존성까지 내려가 확인한다.
        assert get_admin_user in calls, (
            f"{r.path}: require_world_operator가 관리자를 요구하지 않는다")


def _all_dependency_calls(dependant):
    calls = set()
    for d in dependant.dependencies:
        calls.add(d.call)
        calls |= _all_dependency_calls(d)
    return calls

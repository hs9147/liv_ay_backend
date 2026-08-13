"""모든 world 라우트는 게이트를 건다 (studio NFR-8 열거 안전망의 world판).

지금 `require_world_actor`는 인증만 확인하지만, 세계 소유·위임 판정이 붙는 자리다.
게이트 없이 라우트가 추가되면 여기서 잡아 — 나중에 판정을 채울 때 빠뜨리지 않는다.
"""
from fastapi.routing import APIRoute

from app.domains.world.deps import require_world_actor
from app.entrypoints.world_api import app

_GATES = {require_world_actor}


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

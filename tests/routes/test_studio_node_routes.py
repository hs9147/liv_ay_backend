"""NFR-8: 모든 studio 노드 라우트는 Pro 접근 게이트(A-1)를 건다.

라우트가 게이트 없이 추가되면 이 테스트가 실패한다 (구 test_studio_projects의
자동 열거 안전망을 노드 그래프 라우트용으로 승계).
"""
from fastapi.routing import APIRoute

from app.domains.studio.deps import require_pro, require_studio_read
from app.entrypoints.studio_api import app

_GATES = {require_pro, require_studio_read}


def _studio_routes():
    return [r for r in app.routes
            if isinstance(r, APIRoute) and r.path.startswith("/api/v1/studio")]


def test_studio_routes_exist():
    assert _studio_routes(), "studio 라우트가 하나도 마운트되지 않음"


def test_every_studio_route_is_pro_gated():
    ungated = []
    for r in _studio_routes():
        gate_calls = {d.call for d in r.dependant.dependencies}
        if not (gate_calls & _GATES):
            ungated.append((sorted(r.methods), r.path))
    assert not ungated, f"게이트 없는 studio 라우트: {ungated}"

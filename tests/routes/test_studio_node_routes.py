"""NFR-8: 모든 studio 노드 라우트는 Pro 접근 게이트(A-1)를 건다.

라우트가 게이트 없이 추가되면 이 테스트가 실패한다 (구 test_studio_projects의
자동 열거 안전망을 노드 그래프 라우트용으로 승계).
"""
from fastapi.routing import APIRoute

from app.core.dependencies import get_admin_user
from app.domains.studio.deps import require_pro, require_studio_read
from app.entrypoints.studio_api import app

# 작가가 부르는 문은 A-1(Pro)로 잠근다. `get_admin_user`는 사람이 아니라 스케줄러가
# 부르는 운영 라우트용이다 — 그쪽에 Pro를 걸면 서비스 계정이 구독을 들고 있어야 한다.
_GATES = {require_pro, require_studio_read, get_admin_user}


def _studio_routes():
    return [r for r in app.routes
            if isinstance(r, APIRoute) and r.path.startswith("/api/v1/studio")]


def test_studio_routes_exist():
    assert _studio_routes(), "studio 라우트가 하나도 마운트되지 않음"


def test_every_studio_route_is_gated():
    ungated = []
    for r in _studio_routes():
        gate_calls = {d.call for d in r.dependant.dependencies}
        if not (gate_calls & _GATES):
            ungated.append((sorted(r.methods), r.path))
    assert not ungated, f"게이트 없는 studio 라우트: {ungated}"


def test_publications_is_not_swallowed_by_the_node_id_route():
    """`/nodes/publications`가 `/nodes/{node_id}`로 먹히지 않는가.

    한 조각 경로라 선언 순서가 곧 동작이다. 뒤에 두면 `node_id="publications"`인
    노드 조회가 되고, 화면에는 **STUDIO_NODE_NOT_FOUND**만 뜬다 — 라우트가 없는 것도
    아니고 게이트에 막힌 것도 아니라서, 서비스 단위 검사로는 영영 안 보인다.
    """
    paths = [r.path for r in _studio_routes()]
    assert "/api/v1/studio/nodes/publications" in paths
    assert paths.index("/api/v1/studio/nodes/publications") < paths.index("/api/v1/studio/nodes/{node_id}")

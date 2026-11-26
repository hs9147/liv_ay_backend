"""앱 웹이 '자체 모델 사용'을 켠 뒤 보내는 요청이 preflight를 통과하는가.

헤더가 allow_headers에 없으면 브라우저는 본 요청을 보내지도 않는다. 그러면 상태 조회가
실패해 설정 칸이 사라지고, 켜 둔 동안엔 앱의 모든 요청이 막힌다(2026-11-26 운영 실측).
"""
import pytest
from fastapi.testclient import TestClient

APP_HEADERS = ["authorization", "content-type", "x-livay-self-model"]


@pytest.mark.parametrize("module,path", [
    ("app.entrypoints.app_api", "/api/v1/admin/self-model"),
    ("app.entrypoints.media_api", "/api/v1/audio/tts"),
])
def test_self_model_header_passes_preflight(module, path):
    import importlib
    mod = importlib.import_module(module)
    origin = mod.settings.origins_list[0]
    res = TestClient(mod.app).options(path, headers={
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": ",".join(APP_HEADERS),
    })
    assert res.status_code == 200, res.text
    allowed = res.headers["access-control-allow-headers"].lower()
    assert "x-livay-self-model" in allowed

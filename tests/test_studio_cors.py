"""Studio 웹이 실제로 보내는 요청이 preflight를 통과하는가.

브라우저만 겪는 실패다. 서버 테스트는 헤더를 마음대로 보내니 전부 통과하고, 라우트도
멀쩡하다. 그런데 allow_headers에 빠진 헤더가 하나라도 있으면 브라우저는 본 요청을
보내지도 않는다 — 화면에는 403도, 오류 코드도 뜨지 않고 그냥 아무것도 되지 않는다.
그래서 "클라이언트가 보내는 헤더 전부"를 여기 적어 두고 서버와 맞춰 본다.
"""
import pytest
from fastapi.testclient import TestClient

# src/shared/api/client.ts가 매 호출에 싣는 것들.
CLIENT_HEADERS = ["authorization", "content-type", "x-request-id"]

ORIGIN = "https://studio.liv-ay.com"  # settings.studio_allowed_origins 기본값


@pytest.fixture(scope="module")
def client():
    from app.entrypoints.studio_api import app

    return TestClient(app)


def _preflight(client, headers: list[str], method: str = "GET"):
    return client.options(
        "/api/v1/studio/nodes",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": ",".join(headers),
        },
    )


def test_the_headers_the_studio_web_sends_are_allowed(client):
    res = _preflight(client, CLIENT_HEADERS)
    assert res.status_code == 200, res.text
    assert res.headers["access-control-allow-origin"] == ORIGIN


@pytest.mark.parametrize("header", CLIENT_HEADERS)
def test_each_one_alone_is_allowed(client, header):
    # 어느 하나가 빠졌는지 실패 메시지로 바로 보이게 한 개씩도 본다.
    assert _preflight(client, [header]).status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
def test_the_methods_the_client_uses_are_allowed(client, method):
    assert _preflight(client, CLIENT_HEADERS, method).status_code == 200


def test_an_unknown_origin_is_still_refused(client):
    res = _preflight(client, CLIENT_HEADERS)
    other = client.options(
        "/api/v1/studio/nodes",
        headers={
            "Origin": "https://not-ours.example",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": ",".join(CLIENT_HEADERS),
        },
    )
    assert res.headers.get("access-control-allow-origin") == ORIGIN
    assert other.headers.get("access-control-allow-origin") != "https://not-ours.example"

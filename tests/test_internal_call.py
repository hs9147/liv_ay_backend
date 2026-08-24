"""서비스끼리 부르는 자리 — 열려 있으면 돈이 나가고, 막히면 조용히 안 돈다.

내부 엔드포인트는 **과금 없이 AI를 돌린다.** 인증이 헐거우면 남이 우리 예산으로
그림을 굽는다. 반대로 위임이 안 걸리면 풀이 영영 안 차는데 화면은 커버 그림으로
그럴듯하게 나온다 — 둘 다 조용하다. 그래서 양쪽을 다 고정한다.
"""
import asyncio
import logging

import pytest
from fastapi import HTTPException

from app.core import internal_auth as mod
from app.domains.game.services import party_service
from app.models.image import ImageStyle

TOKEN = "Bearer oidc-token"
SA_NAME = "liv-ay-backend"
PROJECT = "liv-ay-proj"
OURS = f"{SA_NAME}@{PROJECT}.iam.gserviceaccount.com"


def _settings(monkeypatch, name):
    monkeypatch.setattr(mod, "get_settings", lambda: type("S", (), {
        "internal_caller_sa_name": name, "gcp_project_id": PROJECT})())


# ── 받는 쪽: 누가 부를 수 있나 ──────────────────────────────────

def _verify(monkeypatch, claims, *, expected=SA_NAME, authorization=TOKEN):
    _settings(monkeypatch, expected)
    monkeypatch.setattr(
        mod.google_id_token, "verify_oauth2_token",
        lambda token, request, audience: claims)
    return asyncio.run(mod.verify_internal_caller(authorization=authorization))


def test_우리_서비스_계정이면_통과한다(monkeypatch):
    """이름과 프로젝트 ID를 붙여 이메일을 만든다 — 프로젝트 ID는 시크릿이라
    추적되는 설정 파일에 전체 이메일을 적어 둘 수 없다."""
    assert _verify(
        monkeypatch, {"email": OURS, "email_verified": True}) == OURS


def test_설정이_비면_거절한다_열어_두지_않는다(monkeypatch, caplog):
    """이름을 안 넣고 배포했을 때 열려 있으면, 아무나 우리 돈으로 굽는다."""
    with caplog.at_level(logging.ERROR), pytest.raises(HTTPException) as e:
        _verify(monkeypatch, {"email": OURS, "email_verified": True}, expected=None)

    assert e.value.status_code == 403
    assert "INTERNAL_CALLER_SA_NAME" in caplog.text   # 왜 다 막히는지 로그에 있어야 한다


def test_다른_서비스_계정은_거절한다(monkeypatch):
    with pytest.raises(HTTPException) as e:
        _verify(monkeypatch, {"email": "someone@evil.test", "email_verified": True})

    assert e.value.status_code == 403


def test_검증되지_않은_이메일은_거절한다(monkeypatch):
    """이메일 문자열만 보면 아무나 그 값을 실은 토큰을 만들어 온다."""
    with pytest.raises(HTTPException) as e:
        _verify(monkeypatch, {"email": OURS, "email_verified": False})

    assert e.value.status_code == 403


def test_토큰이_틀리면_401(monkeypatch):
    _settings(monkeypatch, SA_NAME)

    def boom(token, request, audience):
        raise ValueError("Token expired")

    monkeypatch.setattr(mod.google_id_token, "verify_oauth2_token", boom)

    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.verify_internal_caller(authorization=TOKEN))

    assert e.value.status_code == 401


def test_audience로_검증한다(monkeypatch):
    """audience를 안 보면 다른 서비스용으로 발급된 토큰이 여기서도 통한다."""
    seen = {}
    _settings(monkeypatch, SA_NAME)
    monkeypatch.setattr(
        mod.google_id_token, "verify_oauth2_token",
        lambda token, request, audience: seen.update(aud=audience) or {
            "email": OURS, "email_verified": True})

    asyncio.run(mod.verify_internal_caller(authorization=TOKEN))

    assert seen["aud"] == mod.INTERNAL_AUDIENCE


# ── 부르는 쪽: 실패해도 던지지 않는다, 대신 남긴다 ──────────────

@pytest.fixture
def fake_post(monkeypatch):
    sent = {}

    class FakeResponse:
        status_code = 200
        text = ""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers):
            sent.update(url=url, json=json, headers=headers)
            return sent.get("response") or FakeResponse()

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: FakeClient())
    monkeypatch.setattr(
        mod.google_id_token, "fetch_id_token", lambda request, audience: "minted")
    return sent


def test_발급받은_토큰을_붙여_보낸다(fake_post):
    asyncio.run(mod.call_internal("https://media/api/v1/internal/x", {"a": 1}))

    assert fake_post["headers"]["Authorization"] == "Bearer minted"
    assert fake_post["json"] == {"a": 1}


def test_서버가_거절하면_남긴다_던지지는_않는다(fake_post, caplog):
    fake_post["response"] = type("R", (), {"status_code": 403, "text": "nope"})()

    with caplog.at_level(logging.ERROR):
        asyncio.run(mod.call_internal("https://media/api/v1/internal/x", {}))

    assert "403" in caplog.text


def test_아예_못_부르면_남긴다_던지지는_않는다(monkeypatch, caplog):
    """백그라운드 태스크라 예외를 올려도 받을 사람이 없다 — 로그가 유일한 흔적이다."""
    def boom(request, audience):
        raise RuntimeError("metadata server unreachable")

    monkeypatch.setattr(mod.google_id_token, "fetch_id_token", boom)

    with caplog.at_level(logging.ERROR):
        asyncio.run(mod.call_internal("https://media/api/v1/internal/x", {}))

    assert "metadata server unreachable" in caplog.text


# ── 갈림길: MEDIA_API_URL이 비면 예전 그대로 ────────────────────

def _fill(monkeypatch, url):
    monkeypatch.setattr(
        party_service, "get_settings", lambda: type("S", (), {"media_api_url": url})())
    svc = party_service.PartyService.__new__(party_service.PartyService)
    svc.db = None
    return svc._fill_pool_background(
        content_id="c1", era="중세", location="북부 성문", world_state={},
        style=ImageStyle.GAME_CG, scene_data={}, time_period="night",
    )


def test_주소가_비면_예전처럼_직접_굽는다(monkeypatch):
    """media-api를 띄우기 전에도, 로컬에서도 돌아야 한다."""
    coro = _fill(monkeypatch, None)
    try:
        assert coro.__qualname__.endswith("generate_pool_background")
    finally:
        coro.close()


def test_주소가_있으면_넘긴다(monkeypatch):
    sent = {}

    async def fake_call(url, payload):
        sent.update(url=url, payload=payload)

    monkeypatch.setattr(party_service, "call_internal", fake_call)

    asyncio.run(_fill(monkeypatch, "https://media/api/v1/"))

    assert sent["url"] == "https://media/api/v1/internal/pool-background"
    # enum 그대로 실으면 안 된다. ImageStyle은 str을 상속해서 `==` 비교로는
    # 구분이 안 되니 타입을 본다.
    assert type(sent["payload"]["style"]) is str
    assert sent["payload"]["style"] == ImageStyle.GAME_CG.value
    assert sent["payload"]["location"] == "북부 성문"


def test_내부_라우트는_media에만_있다():
    """app-api에 있으면 자기 자신을 부르는 길이 생기고, 앱에도 그 주소가 열린다."""
    from app.entrypoints.app_api import app as app_api
    from app.entrypoints.media_api import app as media_api

    def paths(a):
        return {r.path for r in a.routes}

    assert "/api/v1/internal/pool-background" in paths(media_api)
    assert "/api/v1/internal/pool-background" not in paths(app_api)

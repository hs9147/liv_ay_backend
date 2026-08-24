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


# ── 부르는 쪽: 기다리는 호출은 던지고, 곁가지는 남긴다 ──────────
#
# 두 가지가 필요했다. 스튜디오 에셋은 사용자가 결과를 기다리고 보석이 걸려 있어서
# **실패가 예외로 올라와야** 환불이 돈다. 배경 풀 굽기는 응답을 이미 보낸 뒤라
# 예외를 받을 사람이 없어서 **로그가 유일한 흔적이다.** 하나로 합치면 둘 중 하나가
# 조용해진다.

@pytest.fixture
def fake_post(monkeypatch):
    sent = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"url": "https://cdn/made.png"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json, headers):
            sent.update(url=url, json=json, headers=headers)
            return sent.get("response") or FakeResponse()

    def client(**kw):
        sent.update(timeout=kw.get("timeout"))
        return FakeClient()

    monkeypatch.setattr(mod.httpx, "AsyncClient", client)
    monkeypatch.setattr(
        mod.google_id_token, "fetch_id_token", lambda request, audience: "minted")
    return sent


def test_발급받은_토큰을_붙여_보내고_응답을_돌려준다(fake_post):
    out = asyncio.run(mod.call_internal("https://media/api/v1/internal/x", {"a": 1}))

    assert fake_post["headers"]["Authorization"] == "Bearer minted"
    assert fake_post["json"] == {"a": 1}
    assert out == {"url": "https://cdn/made.png"}


def test_기다리는_쪽이_기다릴_시간을_정한다(fake_post):
    """기본값(300s)은 곁가지용이다 — 요청 안에서 기다리는 쪽은 자기 값을 넘긴다."""
    asyncio.run(mod.call_internal("https://media/x", {}, timeout=180.0))
    assert fake_post["timeout"] == 180.0

    asyncio.run(mod.call_internal_quietly("https://media/x", {}))
    assert fake_post["timeout"] == mod._TIMEOUT


def test_기다리는_호출은_서버가_거절하면_던진다(fake_post):
    """스튜디오는 이 예외로 보석을 환불한다 — 삼키면 돈만 빠지고 그림은 없다."""
    def raise_403():
        raise RuntimeError("403 Forbidden")

    fake_post["response"] = type("R", (), {"raise_for_status": lambda _s: raise_403()})()

    with pytest.raises(RuntimeError):
        asyncio.run(mod.call_internal("https://media/api/v1/internal/x", {}))


def test_곁가지_호출은_거절당해도_남기고_넘어간다(fake_post, caplog):
    def raise_403():
        raise RuntimeError("403 Forbidden")

    fake_post["response"] = type("R", (), {"raise_for_status": lambda _s: raise_403()})()

    with caplog.at_level(logging.ERROR):
        asyncio.run(mod.call_internal_quietly("https://media/api/v1/internal/x", {}))

    assert "403" in caplog.text


def test_곁가지_호출은_아예_못_불러도_남기고_넘어간다(monkeypatch, caplog):
    """백그라운드 태스크라 예외를 올려도 받을 사람이 없다 — 로그가 유일한 흔적이다."""
    def boom(request, audience):
        raise RuntimeError("metadata server unreachable")

    monkeypatch.setattr(mod.google_id_token, "fetch_id_token", boom)

    with caplog.at_level(logging.ERROR):
        asyncio.run(mod.call_internal_quietly("https://media/api/v1/internal/x", {}))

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

    monkeypatch.setattr(party_service, "call_internal_quietly", fake_call)

    asyncio.run(_fill(monkeypatch, "https://media/api/v1/"))

    assert sent["url"] == "https://media/api/v1/internal/pool-background"
    # enum 그대로 실으면 안 된다. ImageStyle은 str을 상속해서 `==` 비교로는
    # 구분이 안 되니 타입을 본다.
    assert type(sent["payload"]["style"]) is str
    assert sent["payload"]["style"] == ImageStyle.GAME_CG.value
    assert sent["payload"]["location"] == "북부 성문"


# ── 같은 갈림길, 스튜디오 쪽 ────────────────────────────────────

def _studio_generate(monkeypatch, url):
    from app.domains.studio.services import node_asset_service as studio
    from app.models.image import ImageTarget

    monkeypatch.setattr(
        studio, "get_settings", lambda: type("S", (), {"media_api_url": url})())
    svc = studio.StudioNodeAssetService.__new__(studio.StudioNodeAssetService)
    svc.db = None
    return asyncio.run(svc._generate_image(
        "달빛 성", "", ImageTarget.BACKGROUND, ImageStyle.ANIME))


def test_스튜디오도_주소가_있으면_넘긴다(monkeypatch):
    from app.domains.studio.services import node_asset_service as studio

    sent = {}

    async def fake_call(url, payload, timeout=None):
        sent.update(url=url, payload=payload, timeout=timeout)
        return {"url": "https://cdn/made.png"}

    monkeypatch.setattr(studio, "call_internal", fake_call)

    assert _studio_generate(monkeypatch, "https://media/api/v1") == "https://cdn/made.png"
    assert sent["url"] == "https://media/api/v1/internal/generate-image"
    assert type(sent["payload"]["style"]) is str
    assert type(sent["payload"]["target"]) is str
    # 기본값(300s)을 그냥 쓰면 자기 마감(300s)과 같아져 환불이 돌 틈이 없다.
    assert sent["timeout"] == studio.MEDIA_CALL_TIMEOUT


def test_스튜디오는_실패를_삼키지_않는다(monkeypatch):
    """여기서 삼키면 보석은 빠지고 환불은 안 돈다 — 사용자는 돈만 잃는다."""
    from app.domains.studio.services import node_asset_service as studio

    async def boom(url, payload, timeout=None):
        raise RuntimeError("media-api down")

    monkeypatch.setattr(studio, "call_internal", boom)

    with pytest.raises(RuntimeError):
        _studio_generate(monkeypatch, "https://media/api/v1")


def test_내부_라우트는_media에만_있다():
    """app-api에 있으면 자기 자신을 부르는 길이 생기고, 앱에도 그 주소가 열린다."""
    from app.entrypoints.app_api import app as app_api
    from app.entrypoints.media_api import app as media_api

    def paths(a):
        return {r.path for r in a.routes}

    for p in ("/api/v1/internal/pool-background", "/api/v1/internal/generate-image"):
        assert p in paths(media_api)
        assert p not in paths(app_api)

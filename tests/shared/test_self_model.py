import asyncio
import contextvars
from types import SimpleNamespace

import httpx
import pytest

from app.shared import self_model
from app.shared.vertex_ai_service import VertexAIService


def _settings(base_url, image_url=None, tts_url=None):
    return SimpleNamespace(
        ollama_base_url=base_url, ollama_model="qwen3:8b",
        ollama_connect_timeout=0.5, ollama_timeout=5.0,
        ai_provider_gameplay="vertex",
        self_image_url=image_url, self_image_checkpoint=None, self_image_timeout=5.0,
        self_image_checkpoint_realistic=None, self_image_checkpoint_semi_realistic=None,
        self_image_checkpoint_real_anime=None,
        self_image_checkpoint_adult=None, self_image_checkpoint_adult_realistic=None,
        self_image_checkpoint_adult_semi_realistic=None,
        self_model_token=None,
        self_tts_url=tts_url, self_tts_model="qwen-tts", self_tts_seed=7,
        self_tts_instruct_male="male voice", self_tts_instruct_female="female voice",
    )


def _in_fresh_context(coro_fn):
    """컨텍스트 변수가 테스트 사이에 새지 않게 새 컨텍스트에서 돌린다."""
    return contextvars.Context().run(lambda: asyncio.run(coro_fn()))


def _mock_client(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(self_model.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_call_ollama_sends_schema_and_turns_off_thinking(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("http://pc:11434"))
    seen = {}

    def handler(req):
        seen.update(httpx.Response(200, content=req.content).json())
        return httpx.Response(200, json={"model": "qwen3:8b", "message": {"content": '{"a": 1}'}})

    _mock_client(monkeypatch, handler)
    text, cost = asyncio.run(self_model.call_ollama("sys", "hi", 100, fmt="json"))
    assert (text, cost) == ('{"a": 1}', 0.0)
    assert seen["format"] == "json" and seen["think"] is False and seen["stream"] is False
    assert seen["messages"][0] == {"role": "system", "content": "sys"}
    assert seen["options"]["num_predict"] == 100


def test_response_format_maps_gemini_arguments():
    from app.shared.vertex_ai_service import SceneResponseSchema
    assert self_model.response_format(None, False) is None
    assert self_model.response_format(None, True) == "json"
    assert self_model.response_format(SceneResponseSchema)["type"] == "object"


def test_unreachable_ollama_falls_back_to_gemini(monkeypatch):
    # 닫힌 포트: PC가 꺼진 상황
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("http://127.0.0.1:9"))
    import app.shared.vertex_ai_service as vas
    monkeypatch.setattr(vas, "get_settings", lambda: _settings("http://127.0.0.1:9"))
    monkeypatch.setattr(vas, "_ensure_genai_init", lambda *a, **k: None)

    async def run():
        self_model.request_self_model()
        # Gemini 경로까지 내려왔다는 뜻(클라이언트 없음)
        with pytest.raises(ImportError):
            await VertexAIService()._call_gemini("sys", "hi")
    _in_fresh_context(run)


def test_not_requested_never_calls_ollama(monkeypatch):
    import app.shared.vertex_ai_service as vas
    monkeypatch.setattr(vas, "get_settings", lambda: _settings("http://pc:11434"))
    monkeypatch.setattr(vas, "_ensure_genai_init", lambda *a, **k: None)

    async def boom(*a, **k):
        raise AssertionError("must not call Ollama")
    monkeypatch.setattr(vas, "call_ollama", boom)

    async def run():
        with pytest.raises(ImportError):
            await VertexAIService()._call_gemini("sys", "hi")
    _in_fresh_context(run)


def test_stream_uses_ollama_and_groups_words(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("http://pc:11434"))
    lines = "\n".join(
        '{"message": {"content": "%s"}}' % t for t in ["안녕", "하세요 반", "가워요"]
    ) + "\n"
    _mock_client(monkeypatch, lambda req: httpx.Response(200, content=lines.encode()))

    async def run():
        self_model.request_self_model()
        out = [item async for item in VertexAIService().stream_situation("sys", "hi")]
        chunks = [c for c, _ in out if c is not None]
        assert chunks == ["안녕하세요 ", "반가워요"]
        assert out[-1] == (None, ("안녕하세요 반가워요", 0.0))
    _in_fresh_context(run)


def test_status_reports_reachability_and_model(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("http://pc:11434"))
    _mock_client(monkeypatch, lambda req: httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]}))
    st = asyncio.run(self_model.status())
    assert {k: st[k] for k in ("configured", "model", "reachable", "model_ready")} == \
        {"configured": True, "model": "qwen3:8b", "reachable": True, "model_ready": True}
    assert st["image"] == {"configured": False, "reachable": False, "models": [], "adult_ok": False}
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings(None))
    assert asyncio.run(self_model.status())["configured"] is False


def test_image_models_list_configured_checkpoints(monkeypatch):
    st = _settings("http://pc:11434", image_url="http://pc:7860")
    st.self_image_checkpoint = "animagine-xl-4.0-opt.safetensors"
    st.self_image_checkpoint_semi_realistic = "DreamShaperXL_Turbo_v2_1.safetensors"
    monkeypatch.setattr(self_model, "get_settings", lambda: st)
    assert self_model.image_models() == [
        {"style": "anime", "name": "animagine-xl-4.0-opt",
         "choices": [{"name": "animagine-xl-4.0-opt", "adult": False}]},
        {"style": "semi_realistic", "name": "DreamShaperXL_Turbo_v2_1",
         "choices": [{"name": "DreamShaperXL_Turbo_v2_1", "adult": False}]},
    ]


def test_image_models_join_candidates(monkeypatch):
    st = _settings("http://pc:11434", image_url="http://pc:7860")
    st.self_image_checkpoint_realistic = "a.safetensors, b.safetensors"
    monkeypatch.setattr(self_model, "get_settings", lambda: st)
    assert self_model.image_models() == [{"style": "realistic", "name": "a, b", "choices": [
        {"name": "a", "adult": False}, {"name": "b", "adult": False}]}]


def _adult_settings():
    st = _settings("http://pc:11434", image_url="http://pc:7860")
    st.self_image_checkpoint = "animagine.safetensors"
    st.self_image_checkpoint_adult = "wai.safetensors, noob.safetensors"
    st.self_image_checkpoint_adult_realistic = "asian.safetensors"
    return st


def test_adult_models_are_listed_only_when_allowed(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", _adult_settings)
    assert self_model.image_models() == [
        {"style": "anime", "name": "animagine", "choices": [{"name": "animagine", "adult": False}]}]
    assert self_model.image_models(adult_ok=True) == [
        {"style": "anime", "name": "animagine", "choices": [
            {"name": "animagine", "adult": False}, {"name": "wai", "adult": True}, {"name": "noob", "adult": True}]},
        {"style": "realistic", "name": "", "choices": [{"name": "asian", "adult": True}]},
    ]


@pytest.mark.parametrize("header,adult_ok,expected", [
    ("anime=noob;realistic=asian", True, {"anime": "noob.safetensors", "realistic": "asian.safetensors"}),
    ("anime=noob;realistic=asian", False, {"anime": None, "realistic": None}),   # 성인 모델은 허용 없이 못 고른다
    ("anime=animagine", False, {"anime": "animagine.safetensors", "realistic": None}),
    ("anime=unknown", True, {"anime": None, "realistic": None}),                 # 목록에 없는 이름은 무시
])
def test_chosen_checkpoint_respects_the_allowed_list(monkeypatch, header, adult_ok, expected):
    monkeypatch.setattr(self_model, "get_settings", _adult_settings)

    async def run():
        self_model.request_self_model(header, adult_ok)
        got = {k: (self_model.chosen_checkpoint(k) or {}).get("file") for k in expected}
        assert got == expected
    _in_fresh_context(run)


def test_image_choice_header_needs_nsfw_unfiltered(mocker, monkeypatch):
    from app.core.dependencies import get_current_user
    monkeypatch.setattr(self_model, "get_settings", _adult_settings)
    mocker.patch("app.core.dependencies.auth.verify_id_token", return_value={"uid": "u", "admin": True})
    mocker.patch("app.core.dependencies.get_db")
    for unfiltered, expected in ((True, "noob.safetensors"), (False, None)):
        mocker.patch("app.shared.moderation_service.nsfw_unfiltered", return_value=unfiltered)

        async def run():
            await get_current_user("Bearer t", x_livay_self_model="1", x_livay_self_image_model="anime=noob")
            assert (self_model.chosen_checkpoint("anime") or {}).get("file") == expected
        _in_fresh_context(run)


@pytest.mark.parametrize("is_admin_claim,header,expected", [
    (True, "1", True), (False, "1", False), (True, None, False),
])
def test_only_admin_header_turns_self_model_on(mocker, is_admin_claim, header, expected):
    from app.core.dependencies import get_current_user
    mocker.patch("app.core.dependencies.auth.verify_id_token",
                 return_value={"uid": "u", "admin": is_admin_claim})
    if not is_admin_claim:
        doc = mocker.Mock(exists=True)
        doc.to_dict.return_value = {"is_admin": False}
        db = mocker.Mock()
        db.collection.return_value.document.return_value.get.return_value = doc
        mocker.patch("app.core.dependencies.get_db", return_value=db)

    async def run():
        await get_current_user("Bearer t", x_livay_self_model=header)
        assert self_model.self_model_requested() is expected
    _in_fresh_context(run)


def test_header_reaches_endpoint_through_fastapi(mocker):
    """의존성에서 켠 값이 실제 엔드포인트 안에서도 보이는지(요청 사이에는 새지 않는지)."""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from app.core.dependencies import get_current_user

    mocker.patch("app.core.dependencies.auth.verify_id_token", return_value={"uid": "u", "admin": True})
    app = FastAPI()

    @app.get("/probe")
    async def probe(user=Depends(get_current_user)):
        return {"self_model": self_model.self_model_requested()}

    c = TestClient(app)
    auth_h = {"Authorization": "Bearer t"}
    assert c.get("/probe", headers={**auth_h, "X-Livay-Self-Model": "1"}).json() == {"self_model": True}
    assert c.get("/probe", headers=auth_h).json() == {"self_model": False}


# ── 요청이 올 때 교체: LLM ↔ 이미지 ─────────────────────────────

def test_llm_call_unloads_sd_checkpoint_first(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("http://pc:11434", image_url="http://pc:7860"))
    urls = []

    def handler(req):
        urls.append(str(req.url))
        if req.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": "ok"}})
        return httpx.Response(200, json={})

    _mock_client(monkeypatch, handler)
    asyncio.run(self_model.call_ollama("", "hi"))
    assert urls == ["http://pc:7860/sdapi/v1/unload-checkpoint", "http://pc:11434/api/chat"]


def test_sd_generate_unloads_llm_then_reloads_checkpoint(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("http://pc:11434", image_url="http://pc:7860"))
    calls = []

    def handler(req):
        body = httpx.Response(200, content=req.content).json() if req.content else {}
        calls.append((req.url.path, body))
        if req.url.path == "/sdapi/v1/txt2img":
            return httpx.Response(200, json={"images": ["QUJD"]})
        return httpx.Response(200, json={})

    _mock_client(monkeypatch, handler)
    url = asyncio.run(self_model.sd_generate({"prompt": "cat"}))
    assert url == "data:image/png;base64,QUJD"
    assert calls[0] == ("/api/generate", {"model": "qwen3:8b", "keep_alive": 0})
    assert [c[0] for c in calls[1:]] == ["/sdapi/v1/reload-checkpoint", "/sdapi/v1/txt2img"]


def test_sd_generate_unreachable_raises_unavailable(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings(None, image_url="http://127.0.0.1:9"))
    with pytest.raises(self_model.SelfModelUnavailable):
        asyncio.run(self_model.sd_generate({"prompt": "cat"}))


def _image_service(mocker):
    from app.domains.media.services import image_gen_service as igs
    svc = igs.ImageGenService.__new__(igs.ImageGenService)
    mocker.patch.object(igs.settings, "self_image_url", "http://pc:7860", create=True)
    mocker.patch.object(igs.settings, "self_image_checkpoint", "anime.safetensors", create=True)
    mocker.patch.object(igs.settings, "self_image_checkpoint_realistic", "real.safetensors", create=True)
    mocker.patch.object(igs.settings, "self_image_checkpoint_semi_realistic", None, create=True)
    mocker.patch.object(svc, "_resolve_provider", return_value="vertex")
    mocker.patch.object(svc, "_call_vertex_imagen", mocker.AsyncMock(return_value="https://vertex/img"))
    return igs, svc


def test_image_uses_self_model_when_requested(mocker):
    igs, svc = _image_service(mocker)
    sd = mocker.patch.object(igs, "sd_generate", mocker.AsyncMock(return_value="data:image/png;base64,X"))

    async def run():
        self_model.request_self_model()
        assert await svc._call_provider("cat", "", igs.ImageTarget.SCENE) == "data:image/png;base64,X"
    _in_fresh_context(run)
    # 자체 모델은 1인만 그린다: 장면에도 1인 태그가 붙는다
    assert sd.await_args.args[0]["prompt"].startswith("solo, single character")
    assert "cat, masterpiece" in sd.await_args.args[0]["prompt"]


def test_self_image_portrait_is_solo_and_blocks_extra_people(mocker):
    igs, svc = _image_service(mocker)
    sd = mocker.patch.object(igs, "sd_generate", mocker.AsyncMock(return_value="data:image/png;base64,X"))

    async def run(style):
        self_model.request_self_model()
        await svc._call_provider("a red-faced general", "text, watermark", igs.ImageTarget.CHARACTER, style)
        return sd.await_args.args[0]

    anime = _in_fresh_context(lambda: run(igs.ImageStyle.ANIME))
    assert anime["prompt"].startswith("solo, single character") and "a red-faced general" in anime["prompt"]
    assert anime["negative_prompt"].startswith("text, watermark, 2girls, 2boys, multiple girls")
    assert "masterpiece" in anime["prompt"]
    real = _in_fresh_context(lambda: run(igs.ImageStyle.REALISTIC))
    assert "RAW photo" in real["prompt"] and "anime" in real["negative_prompt"] and "masterpiece" not in real["prompt"]


def test_image_falls_back_when_pc_off_and_ignores_self_when_not_requested(mocker):
    igs, svc = _image_service(mocker)
    mocker.patch.object(igs, "sd_generate", mocker.AsyncMock(side_effect=self_model.SelfModelUnavailable("off")))

    async def requested():
        self_model.request_self_model()
        assert await svc._call_provider("cat", "", igs.ImageTarget.SCENE) == "https://vertex/img"
    _in_fresh_context(requested)

    async def not_requested():
        assert await svc._call_provider("cat", "", igs.ImageTarget.SCENE) == "https://vertex/img"
    _in_fresh_context(not_requested)
    assert igs.sd_generate.await_count == 1


# ── 음성 ────────────────────────────────────────────────────

def test_tts_self_provider_only_when_requested_and_separate_cache(mocker):
    from app.domains.media.services import tts_service as tts
    mocker.patch("app.core.config.get_settings", return_value=SimpleNamespace(
        tts_provider="chirp3", tts_provider_ko=None, tts_voice_ko_male=None, tts_voice_ko_female=None,
        self_tts_url="http://mini:18880/v1", self_tts_instruct_male="male voice", self_tts_instruct_female="female voice",
    ))

    async def run():
        normal = tts.TTSService._resolve_params("안녕", "차분", 0.0, 1.0, "ko", "male", "성인")
        self_model.request_self_model()
        mine = tts.TTSService._resolve_params("안녕", "차분", 0.0, 1.0, "ko", "male", "성인")
        assert normal[0] == "chirp3" and mine[0] == "self" and mine[3] == "male voice"
        assert normal[4] != mine[4]
    _in_fresh_context(run)


def test_tts_self_falls_back_to_language_provider(mocker):
    from app.domains.media.services import tts_service as tts
    mocker.patch("app.core.config.get_settings", return_value=SimpleNamespace(
        tts_provider="chirp3", tts_provider_ko="elevenlabs", tts_voice_ko_female="v1",
        self_tts_instruct_female="female voice",
    ))
    mocker.patch("app.shared.self_model.speech_sync", side_effect=self_model.SelfModelUnavailable("off"))
    eleven = mocker.Mock(return_value=b"RIFF-eleven")
    mocker.patch.dict(tts._PROVIDERS, {"elevenlabs": eleven})
    out = tts._synthesize_self_sync("안녕", "차분", 0.0, 1.0, "ko", "female", "female voice")
    assert out == b"RIFF-eleven"
    assert eleven.call_args.args[-1] == "v1"


def test_speech_sync_sends_qwen_instruct_language_and_seed(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings(None, tts_url="http://mini:18880/v1"))
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen.update(httpx.Response(200, content=req.content).json())
        return httpx.Response(200, content=b"RIFFwav")

    real = httpx.Client
    monkeypatch.setattr(self_model.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert self_model.speech_sync("안녕", "female voice", 0.9, "ko") == b"RIFFwav"
    assert seen["url"] == "http://mini:18880/v1/audio/speech"
    assert (seen["model"], seen["instruct"], seen["lang_code"], seen["seed"], seen["response_format"]) == \
        ("qwen-tts", "female voice", "korean", 7, "wav")


def test_self_image_picks_checkpoint_by_style(mocker):
    igs, svc = _image_service(mocker)
    sd = mocker.patch.object(igs, "sd_generate", mocker.AsyncMock(return_value="data:image/png;base64,X"))

    async def run(style):
        self_model.request_self_model()
        await svc._call_provider("cat", "", igs.ImageTarget.SCENE, style)
        return sd.await_args.args[0]

    real = _in_fresh_context(lambda: run(igs.ImageStyle.REALISTIC))
    assert real["override_settings"]["sd_model_checkpoint"] == "real.safetensors" and real["cfg_scale"] == 4.5
    # 세미리얼 체크포인트가 없으면 기본(애니)으로 그린다
    semi = _in_fresh_context(lambda: run(igs.ImageStyle.SEMI_REALISTIC))
    assert semi["override_settings"]["sd_model_checkpoint"] == "anime.safetensors" and semi["steps"] == 25
    # 터보 체크포인트는 실사 칸에 있어도 터보 설정(8단계, CFG 2)으로 그린다
    mocker.patch.object(igs.settings, "self_image_checkpoint_realistic", "DreamShaperXL_Turbo_v2_1.safetensors", create=True)
    turbo = _in_fresh_context(lambda: run(igs.ImageStyle.REALISTIC))
    assert (turbo["steps"], turbo["cfg_scale"]) == (8, 2.0)


def test_self_image_uses_chosen_checkpoint_and_guards_adult_models(mocker, monkeypatch):
    igs, svc = _image_service(mocker)
    sd = mocker.patch.object(igs, "sd_generate", mocker.AsyncMock(return_value="data:image/png;base64,X"))
    monkeypatch.setattr(self_model, "get_settings", _adult_settings)

    async def run(style, header, adult_ok):
        self_model.request_self_model(header, adult_ok)
        await svc._call_provider("cat", "", igs.ImageTarget.SCENE, style)
        return sd.await_args.args[0]

    noob = _in_fresh_context(lambda: run(igs.ImageStyle.ANIME, "anime=noob", True))
    assert noob["override_settings"]["sd_model_checkpoint"] == "noob.safetensors"
    assert "loli" in noob["negative_prompt"]
    # 실사 칸이 비어 있어도 고른 성인 실사 모델로, 실사 설정으로 그린다
    asian = _in_fresh_context(lambda: run(igs.ImageStyle.REALISTIC, "realistic=asian", True))
    assert asian["override_settings"]["sd_model_checkpoint"] == "asian.safetensors" and asian["cfg_scale"] == 4.5
    # 허용이 없으면 고른 성인 모델을 무시하고 칸 기본으로
    plain = _in_fresh_context(lambda: run(igs.ImageStyle.ANIME, "anime=noob", False))
    assert plain["override_settings"]["sd_model_checkpoint"] == "anime.safetensors"
    assert "loli" not in plain["negative_prompt"]


def test_real_anime_draws_from_its_pool_with_tag_settings(mocker, monkeypatch):
    igs, svc = _image_service(mocker)
    sd = mocker.patch.object(igs, "sd_generate", mocker.AsyncMock(return_value="data:image/png;base64,X"))
    mocker.patch.object(igs.settings, "self_image_checkpoint_real_anime",
                        "RaemuXLv3.safetensors,yomama25DIllustrious_illustriousV20.safetensors", create=True)

    async def run(target):
        self_model.request_self_model()
        await svc._call_provider("1girl, cafe", "", target, igs.ImageStyle.REAL_ANIME)
        return sd.await_args.args[0]

    # 장부에 인물을 잘한다고 적힌 yomama가 인물 그림을 맡는다
    char = _in_fresh_context(lambda: run(igs.ImageTarget.CHARACTER))
    assert char["override_settings"]["sd_model_checkpoint"] == "yomama25DIllustrious_illustriousV20.safetensors"
    assert char["prompt"].endswith(igs.SDXL_QUALITY_REAL_ANIME[0]) and char["cfg_scale"] == 6.0
    # 장부에 없는 종류는 적은 순서대로
    bg = _in_fresh_context(lambda: run(igs.ImageTarget.BACKGROUND))
    assert bg["override_settings"]["sd_model_checkpoint"] == "RaemuXLv3.safetensors"


def test_real_anime_is_listed_as_its_own_style(monkeypatch):
    st = _settings("http://pc:11434", image_url="http://pc:7860")
    st.self_image_checkpoint_real_anime = "a.safetensors,b.safetensors"
    monkeypatch.setattr(self_model, "get_settings", lambda: st)
    assert self_model.image_models() == [{"style": "real_anime", "name": "a, b", "choices": [
        {"name": "a", "adult": False}, {"name": "b", "adult": False}]}]


def test_token_is_sent_as_bearer_to_self_model_servers(monkeypatch):
    s = _settings("http://pc:11434")
    s.self_model_token = "tok"
    monkeypatch.setattr(self_model, "get_settings", lambda: s)
    seen = []

    def handler(req):
        seen.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"message": {"content": "ok"}})

    _mock_client(monkeypatch, handler)
    asyncio.run(self_model.call_ollama("", "hi"))
    assert seen == ["Bearer tok"]


def test_gateway_502_means_pc_off_and_falls_back(monkeypatch):
    """공개 입구 뒤에서 PC가 꺼져 있으면 Caddy가 502를 준다 — 연결 실패와 똑같이 다룬다."""
    s = _settings("https://ai.example/ollama", image_url="https://ai.example/sd")
    monkeypatch.setattr(self_model, "get_settings", lambda: s)
    _mock_client(monkeypatch, lambda req: httpx.Response(502))
    with pytest.raises(self_model.SelfModelUnavailable):
        asyncio.run(self_model.call_ollama("", "hi"))
    with pytest.raises(self_model.SelfModelUnavailable):
        asyncio.run(self_model.sd_generate({"prompt": "cat"}))


def test_other_http_errors_still_raise(monkeypatch):
    monkeypatch.setattr(self_model, "get_settings", lambda: _settings("https://ai.example/ollama"))
    _mock_client(monkeypatch, lambda req: httpx.Response(401))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(self_model.call_ollama("", "hi"))


def test_pick_checkpoint_follows_the_ledger(monkeypatch):
    monkeypatch.setattr(self_model, "SELF_IMAGE_LEDGER", {
        "fast": {"good": set(), "weak": {"character"}},
        "faces": {"good": {"character"}, "weak": set()},
    })
    pool = ["fast.safetensors", "faces.safetensors"]
    assert self_model.pick_checkpoint(pool, "character") == ("faces.safetensors", "good at character")
    assert self_model.pick_checkpoint(pool, "background") == ("fast.safetensors", "not marked weak")
    assert self_model.pick_checkpoint(["fast.safetensors"], "character") == ("fast.safetensors", "all marked weak")

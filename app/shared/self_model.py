"""자체 모델 — 어드민이 앱 설정에서 켠 요청만 게임 AI·이미지·음성을 자체 서버로 돌린다.

자체 서버는 쓸 때만 켜는 PC(RTX 4060 8GB) 하나다. LLM은 Ollama, 이미지는 SD WebUI
(Forge, A1111 호환 API)로 부른다. 음성만은 Mac mini의 mlx-audio 서버(Qwen3-TTS,
OpenAI 호환 /v1/audio/speech)로 간다 — PC의 GPU를 쓰지 않는다.

그래픽 메모리 8GB에는 LLM과 SDXL이 같이 못 앉는다. 그래서 **요청이 올 때 교체한다**:
LLM을 부르기 전에 SD 체크포인트를 내리고, 이미지를 그리기 전에 Ollama 모델을 내린다.
상태를 기억하지 않고 매번 상대를 내리니 app-api·media-api처럼 프로세스가 갈라져
있어도 맞는다(이미 내려가 있으면 아무 일도 없다). 한 프로세스 안에서는 `_gpu`
잠금으로 LLM과 이미지가 겹치지 않게 줄 세운다.

공통 규칙:
- 어드민 요청에 `X-Livay-Self-Model: 1` 헤더가 있을 때만 이 요청에서 자체 모델을 쓴다
  (`get_current_user`가 이 컨텍스트 변수를 켠다. 일반 사용자는 헤더를 보내도 무시).
- 이미지는 어드민이 화풍별 체크포인트를 고를 수 있다(`X-Livay-Self-Image-Model:
  anime=<이름>;realistic=<이름>`). 고를 수 있는 것은 그 화풍 칸의 후보, NSFW 필터를 해제한
  어드민이면 성인 모델 후보까지다. 목록에 없는 이름은 무시하고 칸 기본으로 그린다.
- Ollama에 연결이 안 되면(PC 꺼짐) `SelfModelUnavailable`을 던지고, 부르는 쪽이
  평소 경로(Gemini)로 넘어간다. 연결된 뒤에 나는 오류는 그대로 올린다.
- 비용은 0원으로 센다(집 PC 전기만 든다).
"""
from contextvars import ContextVar
import json
import logging

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_requested: ContextVar[bool] = ContextVar("self_model_requested", default=False)
# 어드민이 고른 화풍별 체크포인트 이름(확장자 뺀 것)과, 성인 모델 후보까지 쓸 수 있는지
_image_choice: ContextVar[dict | None] = ContextVar("self_image_choice", default=None)
_adult_ok: ContextVar[bool] = ContextVar("self_image_adult_ok", default=False)


class SelfModelUnavailable(Exception):
    """Ollama에 닿지 않음(꺼져 있거나 설정 없음) — 평소 모델로 넘어갈 신호."""


def request_self_model(image_choice: str | None = None, adult_ok: bool = False) -> None:
    _requested.set(True)
    _image_choice.set(parse_image_choice(image_choice))
    _adult_ok.set(adult_ok)


def parse_image_choice(value: str | None) -> dict:
    """`anime=a;realistic=b` → {"anime": "a", "realistic": "b"}"""
    out = {}
    for part in (value or "").split(";"):
        style, _, name = part.partition("=")
        if style.strip() and name.strip():
            out[style.strip()] = name.strip()
    return out


def self_model_requested() -> bool:
    return _requested.get()


import asyncio  # noqa: E402

# 한 프로세스 안에서 GPU를 쓰는 일(LLM·이미지)을 한 번에 하나씩
_gpu = asyncio.Lock()
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)


async def _post_quietly(url: str, body: dict | None = None) -> None:
    """상대 모델 내리기. 꺼져 있거나 이미 내려가 있어도 조용히 넘어간다."""
    try:
        async with httpx.AsyncClient(headers=_headers(), timeout=httpx.Timeout(30.0, connect=get_settings().ollama_connect_timeout)) as client:
            await client.post(url, json=body or {})
    except httpx.HTTPError as e:
        logger.info(f"Self model swap skipped ({url}): {e}")


async def _free_llm() -> None:
    s = get_settings()
    if s.ollama_base_url:
        await _post_quietly(f"{s.ollama_base_url.rstrip('/')}/api/generate", {"model": s.ollama_model, "keep_alive": 0})


async def _free_image() -> None:
    s = get_settings()
    if s.self_image_url:
        await _post_quietly(f"{s.self_image_url.rstrip('/')}/sdapi/v1/unload-checkpoint")


def _headers() -> dict:
    """공개 주소 뒤의 자체 모델 서버는 Bearer 토큰을 요구한다(로컬 터널이면 토큰 없음)."""
    token = get_settings().self_model_token
    return {"Authorization": f"Bearer {token}"} if token else {}


# 공개 입구(Caddy) 뒤에서는 PC·Mac이 꺼져 있으면 연결 실패 대신 이 코드가 온다
_GATEWAY_DOWN = (502, 503, 504)


def _ok(resp: httpx.Response) -> httpx.Response:
    """장비가 꺼져 있다는 응답은 SelfModelUnavailable로, 그 밖의 오류는 그대로 올린다."""
    if resp.status_code in _GATEWAY_DOWN:
        raise SelfModelUnavailable(f"self model gateway {resp.status_code}")
    resp.raise_for_status()
    return resp


def _timeout() -> httpx.Timeout:
    s = get_settings()
    return httpx.Timeout(s.ollama_timeout, connect=s.ollama_connect_timeout)


def _base_url() -> str:
    url = get_settings().ollama_base_url
    if not url:
        raise SelfModelUnavailable("OLLAMA_BASE_URL is not set")
    return url.rstrip("/")


def _payload(system_prompt: str, user_message: str, max_output_tokens: int, fmt, stream: bool) -> dict:
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_message})
    body = {
        "model": get_settings().ollama_model,
        "messages": messages,
        "stream": stream,
        # 생각 모드(qwen3 등)는 끈다. 장면 JSON 앞에 생각 글이 붙지 않게
        "think": False,
        "options": {"temperature": 0.0, "num_predict": max_output_tokens},
    }
    if fmt is not None:
        body["format"] = fmt
    return body


def response_format(response_schema=None, json_mime: bool = False):
    """Gemini 쪽 인자를 Ollama `format`으로: pydantic 모델이면 그 JSON 스키마, JSON만 원하면 "json"."""
    if response_schema is not None:
        if hasattr(response_schema, "model_json_schema"):
            return response_schema.model_json_schema()
        if isinstance(response_schema, dict):
            return response_schema
        return "json"
    return "json" if json_mime else None


async def call_ollama(
    system_prompt: str, user_message: str, max_output_tokens: int = 2048, fmt=None,
) -> tuple[str, float]:
    """한 번에 받는 호출 — 반환: (원문, cost_krw=0.0)"""
    url = f"{_base_url()}/api/chat"
    async with _gpu:
        await _free_image()
        try:
            async with httpx.AsyncClient(headers=_headers(), timeout=_timeout()) as client:
                resp = await client.post(url, json=_payload(system_prompt, user_message, max_output_tokens, fmt, False))
        except _CONNECT_ERRORS as e:
            raise SelfModelUnavailable(f"Ollama unreachable: {e}") from e
    data = _ok(resp).json()
    text = ((data.get("message") or {}).get("content") or "").strip()
    logger.info(
        f"Ollama tokens: model={data.get('model')}, max_output_tokens={max_output_tokens}, "
        f"input_tokens={data.get('prompt_eval_count', 0)}, output_tokens={data.get('eval_count', 0)}"
    )
    return text, 0.0


async def stream_ollama(system_prompt: str, user_message: str, max_output_tokens: int = 2048):
    """조각 텍스트를 흘려보낸다. 첫 조각 전에 연결이 안 되면 SelfModelUnavailable."""
    url = f"{_base_url()}/api/chat"
    await _gpu.acquire()
    client = httpx.AsyncClient(headers=_headers(), timeout=_timeout())
    try:
        await _free_image()
        try:
            req = client.build_request("POST", url, json=_payload(system_prompt, user_message, max_output_tokens, None, True))
            resp = await client.send(req, stream=True)
        except _CONNECT_ERRORS as e:
            raise SelfModelUnavailable(f"Ollama unreachable: {e}") from e
        try:
            if resp.status_code in _GATEWAY_DOWN:
                raise SelfModelUnavailable(f"self model gateway {resp.status_code}")
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                piece = json.loads(line)
                text = (piece.get("message") or {}).get("content") or ""
                if text:
                    yield text
        finally:
            await resp.aclose()
    finally:
        await client.aclose()
        _gpu.release()


async def sd_generate(payload: dict, mode: str = "txt2img") -> str:
    """SD WebUI로 그린다 — 반환: data URL. 그리기 전에 Ollama 모델을 내린다."""
    s = get_settings()
    if not s.self_image_url:
        raise SelfModelUnavailable("SELF_IMAGE_URL is not set")
    base = s.self_image_url.rstrip("/")
    async with _gpu:
        await _free_llm()
        try:
            async with httpx.AsyncClient(headers=_headers(), timeout=httpx.Timeout(s.self_image_timeout, connect=s.ollama_connect_timeout)) as client:
                # 내려 둔 체크포인트를 다시 올린다(올라와 있으면 아무 일도 없다)
                _ok(await client.post(f"{base}/sdapi/v1/reload-checkpoint", json={}))
                resp = await client.post(f"{base}/sdapi/v1/{mode}", json=payload)
        except _CONNECT_ERRORS as e:
            raise SelfModelUnavailable(f"SD WebUI unreachable: {e}") from e
    return f"data:image/png;base64,{_ok(resp).json()['images'][0]}"


# Qwen3-TTS가 받는 언어 이름
_TTS_LANG = {"ko": "korean", "en": "english", "ja": "japanese", "zh": "chinese"}


def speech_sync(text: str, instruct: str, speed: float, lang: str) -> bytes:
    """Mac mini의 mlx-audio 서버로 읽는다(동기 — TTS 합성 스레드에서 부른다). 반환: 오디오 바이트(WAV)."""
    s = get_settings()
    if not s.self_tts_url:
        raise SelfModelUnavailable("SELF_TTS_URL is not set")
    try:
        with httpx.Client(headers=_headers(), timeout=httpx.Timeout(60.0, connect=s.ollama_connect_timeout)) as client:
            resp = client.post(
                f"{s.self_tts_url.rstrip('/')}/audio/speech",
                json={"model": s.self_tts_model, "input": text, "instruct": instruct,
                      "lang_code": _TTS_LANG.get(lang, "auto"), "seed": s.self_tts_seed,
                      "response_format": "wav", "speed": speed},
            )
    except _CONNECT_ERRORS as e:
        raise SelfModelUnavailable(f"TTS server unreachable: {e}") from e
    return _ok(resp).content


async def _reachable(url: str) -> bool:
    try:
        async with httpx.AsyncClient(headers=_headers(), timeout=httpx.Timeout(5.0, connect=get_settings().ollama_connect_timeout)) as client:
            return (await client.get(url)).status_code < 500
    except httpx.HTTPError:
        return False


def checkpoint_candidates(value: str | None) -> list[str]:
    """화풍 칸의 체크포인트 후보들 — 쉼표로 여러 개를 적으면 요청마다 그중 하나로 그린다."""
    return [c.strip() for c in (value or "").split(",") if c.strip()]


# 체크포인트 장부 — 무엇을 잘하고 못하는지, 국적 한 단어를 프롬프트에 남길지(nationality: True면 남김,
# 적지 않았으면 지움). 후보군 칸(실사·리얼애니)은 good/weak로 고른다. 확인한 것만 적는다(2026-11-27 인물 셀카 비교).
# 같은 종류를 잘하는 후보가 여럿이면 SELF_IMAGE_CHECKPOINT_REALISTIC에 적은 순서(선호순)로 고른다.
# 새로 확인하면 여기와 docs/self-image-models-review.md를 함께 고친다. 키는 확장자 뺀 체크포인트 이름.
SELF_IMAGE_LEDGER: dict[str, dict] = {
    "leosamsHelloworldXL_helloworldXL70": {
        "good": {"character", "closeup", "cover"}, "weak": set(),
        "note": "동양인 얼굴이 가장 자연스럽고 깔끔하다"},
    "DreamShaperXL_Turbo_v2_1": {
        "good": set(), "weak": set(),
        "note": "터보라 빠르다(8단계). 낮은 CFG라 부정 프롬프트가 약하다"},
    # 리얼애니(애니+실사 혼합 2.5D) 후보 — 2026-11-27 인상착의만 쓴 셀카 비교
    "yomama25DIllustrious_illustriousV20": {
        "good": {"character", "closeup", "cover"}, "weak": set(),
        "note": "가장 깔끔한 2.5D. 세 사람 모두 설정을 따르고 성인 얼굴. 국적어를 넣어도 차이가 작아 지움"},
    "RaemuXLv3": {
        "good": set(), "weak": set(), "nationality": True,
        "note": "Animagine 3.1 + RealCartoon 병합. 빛 번짐·파티클 효과가 과함. 국적어가 없으면 서양 인상"},
    "WillowbarkXL_V1": {
        "good": set(), "weak": set(), "nationality": True,
        "note": "회화풍 2.5D. 국적어가 없으면 서양 인상·나이 들어 보임, 넣으면 동양인 성인 얼굴"},
    # 세미리얼 — 국적어가 없으면 서양·남아시아 인상으로 흐르고, 한 단어를 넣으면 동양인 얼굴
    "realcartoonXL_v6": {"good": set(), "weak": set(), "nationality": True, "note": "세미리얼 칸"},
    "waiREALCN_v110": {"good": set(), "weak": set(), "nationality": True, "note": "성인 세미리얼 후보"},
    "waiREALMIX_v11": {"good": set(), "weak": set(), "nationality": True, "note": "성인 세미리얼 후보"},
    "zavychromaxl_v80": {
        "good": {"character", "closeup", "cover"}, "weak": set(),
        "note": "다듬은 실사 인물. 사용자 실사 선호(2026-11-27). 장면·배경은 아직 안 봄"},
}


def keeps_nationality(checkpoint: str | None) -> bool:
    """이 체크포인트로 그릴 때 국적 한 단어를 프롬프트에 남기는가(장부에 nationality: True)."""
    return bool(checkpoint) and bool(SELF_IMAGE_LEDGER.get(checkpoint.rsplit(".", 1)[0], {}).get("nationality"))


def pick_checkpoint(candidates: list[str], target: str | None) -> tuple[str, str]:
    """장부에서 이 그림 종류(target)를 잘한다고 적힌 후보 → 못한다고 적히지 않은 후보 → 첫 후보 순으로 고른다.
    반환: (체크포인트, 고른 이유)."""
    def entry(c: str) -> dict:
        return SELF_IMAGE_LEDGER.get(c.rsplit(".", 1)[0], {})
    for c in candidates:
        if target and target in entry(c).get("good", ()):
            return c, f"good at {target}"
    for c in candidates:
        if not (target and target in entry(c).get("weak", ())):
            return c, "not marked weak"
    return candidates[0], "all marked weak"


def _name(ckpt: str) -> str:
    return ckpt.rsplit(".", 1)[0] if ckpt.endswith((".safetensors", ".ckpt")) else ckpt


def _slots() -> tuple[tuple[str, list[str], list[str]], ...]:
    """화풍마다 (style, 일반 후보, 성인 모델 후보), 기본(애니)부터."""
    s = get_settings()
    return (
        ("anime", checkpoint_candidates(s.self_image_checkpoint),
         checkpoint_candidates(s.self_image_checkpoint_adult)),
        ("realistic", checkpoint_candidates(s.self_image_checkpoint_realistic),
         checkpoint_candidates(s.self_image_checkpoint_adult_realistic)),
        ("semi_realistic", checkpoint_candidates(s.self_image_checkpoint_semi_realistic),
         checkpoint_candidates(s.self_image_checkpoint_adult_semi_realistic)),
        ("real_anime", checkpoint_candidates(s.self_image_checkpoint_real_anime), []),
    )


def image_choices(style: str, adult_ok: bool) -> list[dict]:
    """이 화풍에서 고를 수 있는 체크포인트 — 일반 후보, 성인 허용이면 성인 모델 후보까지."""
    for st, general, adult in _slots():
        if st == style:
            return ([{"name": _name(c), "file": c, "adult": False} for c in general]
                    + ([{"name": _name(c), "file": c, "adult": True} for c in adult] if adult_ok else []))
    return []


def chosen_checkpoint(style: str) -> dict | None:
    """이 요청에서 어드민이 이 화풍에 고른 체크포인트({name, file, adult}). 고르지 않았거나 고를 수 없는 것이면 None."""
    want = (_image_choice.get() or {}).get(style)
    if not want:
        return None
    return next((c for c in image_choices(style, _adult_ok.get()) if c["name"] == _name(want)), None)


def image_models(adult_ok: bool = False) -> list[dict]:
    """자체 이미지 모델 목록 — 화풍 id(style)가 어느 체크포인트로 그리는지(name, 후보가 여럿이면 쉼표로 이음)와
    고를 수 있는 것(choices). 고를 것이 있는 화풍만, 기본(애니)부터. 성인 모델은 adult_ok일 때만 싣는다."""
    out = []
    for style, general, _ in _slots():
        choices = image_choices(style, adult_ok)
        if choices:
            out.append({"style": style, "name": ", ".join(_name(c) for c in general),
                        "choices": [{"name": c["name"], "adult": c["adult"]} for c in choices]})
    return out


async def status(adult_ok: bool = False) -> dict:
    """어드민 설정 화면용: LLM이 설정됐는지·닿는지·모델이 받아져 있는지, 이미지·음성 서버가 닿는지."""
    s = get_settings()
    out = {
        "configured": bool(s.ollama_base_url), "model": s.ollama_model, "reachable": False, "model_ready": False,
        "image": {"configured": bool(s.self_image_url), "reachable": False, "models": image_models(adult_ok), "adult_ok": adult_ok},
        "tts": {"configured": bool(s.self_tts_url), "reachable": False},
    }
    if s.self_image_url:
        out["image"]["reachable"] = await _reachable(f"{s.self_image_url.rstrip('/')}/sdapi/v1/options")
    if s.self_tts_url:
        out["tts"]["reachable"] = await _reachable(f"{s.self_tts_url.rstrip('/')}/audio/voices")
    if not s.ollama_base_url:
        return out
    try:
        async with httpx.AsyncClient(headers=_headers(), timeout=httpx.Timeout(5.0, connect=s.ollama_connect_timeout)) as client:
            resp = await client.get(f"{_base_url()}/api/tags")
            resp.raise_for_status()
    except httpx.HTTPError:
        return out
    names = {m.get("name") for m in resp.json().get("models", [])}
    out["reachable"] = True
    out["model_ready"] = s.ollama_model in names or f"{s.ollama_model}:latest" in names
    return out

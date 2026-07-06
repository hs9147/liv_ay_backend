"""
TTS 합성 서비스 - 멀티 provider (TTS_PROVIDER 환경변수로 선택)
  - kokoro:     Kokoro-82M ONNX (로컬, 한국어 최적화) — 현재 비활성화(아래 주석 참조)
  - chirp3:     Google Cloud Text-to-Speech Chirp 3 HD
  - elevenlabs: ElevenLabs API

kokoro는 onnxruntime 하위 의존성이 ARM(armv7 등) wheel을 제공하지 않아
로컬/일부 환경에서 빌드가 실패하고, 운영은 chirp3를 사용 중이라 코드/의존성을
주석 처리해 비활성화했다. 재활성화하려면 requirements.txt의 kokoro-onnx/
huggingface-hub 주석과 아래 kokoro 관련 코드 블록의 주석을 해제하면 된다.

(비활성화 전 참고) Kokoro 모델 파일은 첫 호출 시 HuggingFace Hub에서 자동 다운로드됨:
  - hexgrad/Kokoro-82M / kokoro-v1.0.onnx  (~300 MB)
  - hexgrad/Kokoro-82M / voices-v1.0.bin   (~100 MB)
"""
import asyncio
import hashlib
import io
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import numpy as np
import soundfile as sf

logger = logging.getLogger(__name__)

# ── 톤 → 속도 매핑 (provider 공통) ────────────────────────────
_TONE_SPEED: dict[str, float] = {
    "활발": 1.15,
    "냉정": 0.92,
    "다정": 1.0,
    "병약": 0.87,
    "차분": 0.9,
    "거침": 1.05,
    "고상": 0.93,
    "신비": 0.88,
}

# ── 연령대 → 추가 피치(semitone) 매핑 (provider 공통, 기본값: 성인) ──
_AGE_PITCH: dict[str, float] = {
    "아동": 3.0,
    "청소년": 1.5,
    "청년": 0.5,
    "성인": 0.0,
    "중년": -1.0,
    "고령": -2.5,
    "불명": 0.0,
}
_DEFAULT_AGE_GROUP = "성인"

# ── 성별 → 보이스 매핑 (provider별, 기본값: female) ─────────────
# kokoro 비활성화(위 모듈 docstring 참조)로 아래 kokoro 보이스 매핑도 함께 주석 처리
# # Kokoro 한국어 보이스 (로컬 ONNX)
# _KOKORO_VOICE: dict[str, str] = {"male": "km_jun", "female": "kf_bella"}
#
# # fal.ai Kokoro 보이스 (언어별 모델, 한국어는 미지원이라 로컬 ONNX 유지)
# _KOKORO_FAL_MODEL: dict[str, str] = {
#     "en": "fal-ai/kokoro/american-english",
#     "ja": "fal-ai/kokoro/japanese",
#     "zh": "fal-ai/kokoro/mandarin-chinese",
# }
# _KOKORO_FAL_VOICE: dict[str, dict[str, str]] = {
#     "en": {"male": "am_adam", "female": "af_bella"},
#     "ja": {"male": "jm_kumo", "female": "jf_alpha"},
#     "zh": {"male": "zm_yunjian", "female": "zf_xiaobei"},
# }

# Google Cloud TTS Chirp 3 HD 보이스
_CHIRP3_VOICE: dict[str, str] = {"male": "Charon", "female": "Aoede"}

# ElevenLabs 보이스 (eleven_multilingual_v2)
_ELEVENLABS_VOICE: dict[str, str] = {
    "male": "pNInz6obpgDQGcFmaJgB",    # Adam
    "female": "21m00Tcm4TlvDq8ikWAM",  # Rachel
}
_ELEVENLABS_SAMPLE_RATE = 24000

# fal.ai eleven-v3 text-to-dialogue 보이스 (사전정의 보이스 이름)
_ELEVENLABS_FAL_VOICE: dict[str, str] = {"male": "Liam", "female": "Aria"}

_DEFAULT_TONE = "차분"

_LANG_MAP: dict[str, str] = {
    "ko": "ko",
    "en": "en-us",
    "ja": "ja",
    "zh": "cmn",
}

_CHIRP3_LANG_MAP: dict[str, str] = {
    "ko": "ko-KR",
    "en": "en-US",
    "ja": "ja-JP",
    "zh": "cmn-CN",
}

# ── 모델/클라이언트 싱글톤 (스레드 안전) ───────────────────────
# kokoro 비활성화로 관련 싱글톤도 주석 처리
# _kokoro_model = None
# _kokoro_lock = threading.Lock()
_chirp3_client = None
_chirp3_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tts")

# ── 인메모리 캐시 (프론트 수신 실패 시 재시도 대비) ──────────────
_cache: dict[str, bytes] = {}
_CACHE_MAX = 256


# kokoro 비활성화로 모델 로더도 주석 처리
# def _get_kokoro_model():
#     global _kokoro_model
#     if _kokoro_model is not None:
#         return _kokoro_model
#     with _kokoro_lock:
#         if _kokoro_model is not None:
#             return _kokoro_model
#         from kokoro_onnx import Kokoro
#         from huggingface_hub import hf_hub_download
#         logger.info("Downloading/loading Kokoro TTS model...")
#         onnx_path = hf_hub_download("hexgrad/Kokoro-82M", "kokoro-v1.0.onnx")
#         voices_path = hf_hub_download("hexgrad/Kokoro-82M", "voices-v1.0.bin")
#         _kokoro_model = Kokoro(onnx_path, voices_path)
#         logger.info("Kokoro TTS model loaded")
#     return _kokoro_model


def _get_chirp3_client():
    global _chirp3_client
    if _chirp3_client is not None:
        return _chirp3_client
    with _chirp3_lock:
        if _chirp3_client is None:
            from google.cloud import texttospeech
            _chirp3_client = texttospeech.TextToSpeechClient()
    return _chirp3_client


def _pitch_shift(samples: np.ndarray, semitones: float) -> np.ndarray:
    """단순 선형 보간 피치 시프트 (소폭 길이 변화 허용)."""
    factor = 2.0 ** (semitones / 12.0)
    n_out = max(1, int(round(len(samples) / factor)))
    indices = np.linspace(0, len(samples) - 1, n_out)
    return np.interp(indices, np.arange(len(samples)), samples.astype(np.float32)).astype(np.float32)


def _finalize_wav(samples: np.ndarray, sr: int, pitch: float) -> bytes:
    samples = np.asarray(samples, dtype=np.float32)
    if samples.size == 0:
        raise ValueError("TTS synthesis result is empty (no audio samples)")
    if abs(pitch) >= 0.05:
        samples = _pitch_shift(samples, pitch)
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV")
    return buf.getvalue()


# ── Provider별 합성 함수 ──────────────────────────────────────

# kokoro 비활성화로 합성 함수도 주석 처리
# def _synthesize_kokoro_sync(text: str, tone: str, pitch: float, speed: float, lang: str, gender: str, voice: str | None) -> bytes:
#     tone_speed = _TONE_SPEED.get(tone, _TONE_SPEED[_DEFAULT_TONE])
#     effective_speed = tone_speed * float(speed)
#
#     fal_model = _KOKORO_FAL_MODEL.get(lang)
#     if fal_model:
#         from app.core.config import get_settings
#         settings = get_settings()
#         if settings.fal_api_key:
#             return _synthesize_kokoro_fal_sync(text, effective_speed, pitch, lang, gender, voice, fal_model, settings.fal_api_key)
#
#     kokoro_lang = _LANG_MAP.get(lang, "ko")
#     voice = voice or _KOKORO_VOICE.get(gender, _KOKORO_VOICE["female"])
#
#     model = _get_kokoro_model()
#     samples, sr = model.create(text, voice=voice, speed=effective_speed, lang=kokoro_lang)
#     return _finalize_wav(samples, sr, pitch)
#
#
# def _synthesize_kokoro_fal_sync(text: str, effective_speed: float, pitch: float, lang: str, gender: str, voice: str | None, fal_model: str, fal_api_key: str) -> bytes:
#     import httpx
#
#     voice_name = voice or _KOKORO_FAL_VOICE[lang].get(gender, _KOKORO_FAL_VOICE[lang]["female"])
#     response = httpx.post(
#         f"https://fal.run/{fal_model}",
#         headers={"Authorization": f"Key {fal_api_key}"},
#         json={"prompt": text, "voice": voice_name, "speed": effective_speed},
#         timeout=60.0,
#     )
#     response.raise_for_status()
#     audio_url = response.json()["audio"]["url"]
#     audio_resp = httpx.get(audio_url, timeout=30.0)
#     audio_resp.raise_for_status()
#     samples, sr = sf.read(io.BytesIO(audio_resp.content), dtype="float32")
#     return _finalize_wav(samples, sr, pitch)


def _synthesize_chirp3_sync(text: str, tone: str, pitch: float, speed: float, lang: str, gender: str, voice: str | None) -> bytes:
    from google.cloud import texttospeech

    tone_speed = _TONE_SPEED.get(tone, _TONE_SPEED[_DEFAULT_TONE])
    effective_speed = tone_speed * float(speed)
    lang_code = _CHIRP3_LANG_MAP.get(lang, "ko-KR")
    voice_name = voice or _CHIRP3_VOICE.get(gender, _CHIRP3_VOICE["female"])

    client = _get_chirp3_client()
    response = client.synthesize_speech(
        input=texttospeech.SynthesisInput(text=text),
        voice=texttospeech.VoiceSelectionParams(
            language_code=lang_code,
            name=f"{lang_code}-Chirp3-HD-{voice_name}",
        ),
        audio_config=texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.LINEAR16,
            speaking_rate=effective_speed,
        ),
    )
    samples, sr = sf.read(io.BytesIO(response.audio_content), dtype="float32")
    return _finalize_wav(samples, sr, pitch)



def _synthesize_elevenlabs_sync(text: str, tone: str, pitch: float, speed: float, lang: str, gender: str, voice: str | None) -> bytes:
    import httpx
    from app.core.config import get_settings

    tone_speed = _TONE_SPEED.get(tone, _TONE_SPEED[_DEFAULT_TONE])
    effective_speed = max(0.7, min(1.2, tone_speed * float(speed)))
    settings = get_settings()

    if settings.elevenlabs_api_key:
        voice_id = voice or _ELEVENLABS_VOICE.get(gender, _ELEVENLABS_VOICE["female"])
        response = httpx.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
            params={"output_format": f"pcm_{_ELEVENLABS_SAMPLE_RATE}"},
            headers={"xi-api-key": settings.elevenlabs_api_key, "Content-Type": "application/json"},
            json={
                "text": text,
                "model_id": "eleven_multilingual_v2",
                "voice_settings": {"speed": effective_speed},
            },
            timeout=30.0,
        )
        response.raise_for_status()
        pcm_bytes = response.content
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        return _finalize_wav(samples, _ELEVENLABS_SAMPLE_RATE, pitch)

    if settings.fal_api_key:
        voice_name = voice or _ELEVENLABS_FAL_VOICE.get(gender, _ELEVENLABS_FAL_VOICE["female"])
        response = httpx.post(
            "https://fal.run/fal-ai/elevenlabs/text-to-dialogue/eleven-v3",
            headers={"Authorization": f"Key {settings.fal_api_key}"},
            json={
                "inputs": [{"text": text, "voice": voice_name}],
                "output_format": f"pcm_{_ELEVENLABS_SAMPLE_RATE}",
            },
            timeout=60.0,
        )
        response.raise_for_status()
        audio_url = response.json()["audio"]["url"]
        audio_resp = httpx.get(audio_url, timeout=30.0)
        audio_resp.raise_for_status()
        samples = np.frombuffer(audio_resp.content, dtype=np.int16).astype(np.float32) / 32768.0
        return _finalize_wav(samples, _ELEVENLABS_SAMPLE_RATE, pitch)

    raise ValueError("ELEVENLABS_API_KEY or FAL_API_KEY is not configured")


_PROVIDERS = {
    # "kokoro": _synthesize_kokoro_sync,  # 비활성화 (위 주석 참조) — 미지정/알 수 없는 provider와 동일하게 chirp3로 폴백됨
    "chirp3": _synthesize_chirp3_sync,
    "elevenlabs": _synthesize_elevenlabs_sync,
}


def _cache_key(provider: str, text: str, tone: str, pitch: float, speed: float, lang: str, gender: str, voice: str | None) -> str:
    raw = f"{provider}|{text}|{tone}|{pitch:.2f}|{speed:.2f}|{lang}|{gender}|{voice or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()


class TTSService:
    @staticmethod
    def _resolve_params(
        text: str, tone: str, pitch: float, speed: float,
        language: str, gender: str, age_group: str,
    ) -> tuple[str, str, float, str | None, str]:
        """(provider, gender, pitch, voice, cache_key)를 계산."""
        from app.core.config import get_settings
        settings = get_settings()
        provider = getattr(settings, f"tts_provider_{language}", None) or settings.tts_provider
        gender = gender if gender in ("male", "female") else "female"
        pitch = pitch + _AGE_PITCH.get(age_group, _AGE_PITCH[_DEFAULT_AGE_GROUP])
        voice = getattr(settings, f"tts_voice_{language}_{gender}", None)
        key = _cache_key(provider, text, tone, pitch, speed, language, gender, voice)
        return provider, gender, pitch, voice, key

    @staticmethod
    def is_cached(
        text: str,
        tone: str = "차분",
        pitch: float = 0.0,
        speed: float = 1.0,
        language: str = "ko",
        gender: str = "female",
        age_group: str = _DEFAULT_AGE_GROUP,
    ) -> bool:
        """동일 파라미터 요청이 캐시에 존재하는지 여부."""
        _, _, _, _, key = TTSService._resolve_params(text, tone, pitch, speed, language, gender, age_group)
        return key in _cache

    async def synthesize(
        self,
        text: str,
        tone: str = "차분",
        pitch: float = 0.0,
        speed: float = 1.0,
        language: str = "ko",
        gender: str = "female",
        age_group: str = _DEFAULT_AGE_GROUP,
    ) -> bytes:
        """WAV 바이트를 반환. 캐시 히트 시 즉시 반환."""
        provider, gender, pitch, voice, key = self._resolve_params(
            text, tone, pitch, speed, language, gender, age_group,
        )
        if key in _cache:
            return _cache[key]

        sync_fn = _PROVIDERS.get(provider, _synthesize_chirp3_sync)
        loop = asyncio.get_event_loop()
        wav = await loop.run_in_executor(
            _executor,
            partial(sync_fn, text, tone, pitch, speed, language, gender, voice),
        )

        if len(_cache) >= _CACHE_MAX:
            del _cache[next(iter(_cache))]
        _cache[key] = wav
        return wav

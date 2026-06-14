"""
TTS 합성 서비스 - 멀티 provider (TTS_PROVIDER 환경변수로 선택)
  - kokoro:     Kokoro-82M ONNX (로컬, 한국어 최적화)
  - chirp3:     Google Cloud Text-to-Speech Chirp 3 HD
  - elevenlabs: ElevenLabs API

Kokoro 모델 파일은 첫 호출 시 HuggingFace Hub에서 자동 다운로드됩니다.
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

# ── 톤 → 음성 파라미터 매핑 (provider별) ──────────────────────
# Kokoro 한국어 보이스: kf_bella (여성), km_jun (남성)
_TONE_CONFIG: dict[str, dict] = {
    "활발": {"voice": "kf_bella", "speed": 1.15},
    "냉정": {"voice": "km_jun",   "speed": 0.92},
    "다정": {"voice": "kf_bella", "speed": 1.0},
    "병약": {"voice": "kf_bella", "speed": 0.87},
    "차분": {"voice": "km_jun",   "speed": 0.9},
    "거침": {"voice": "km_jun",   "speed": 1.05},
    "고상": {"voice": "kf_bella", "speed": 0.93},
    "신비": {"voice": "kf_bella", "speed": 0.88},
}

# Google Cloud TTS Chirp 3 HD 보이스
_CHIRP3_TONE_CONFIG: dict[str, dict] = {
    "활발": {"voice": "Aoede",  "speed": 1.15},
    "냉정": {"voice": "Charon", "speed": 0.92},
    "다정": {"voice": "Aoede",  "speed": 1.0},
    "병약": {"voice": "Aoede",  "speed": 0.87},
    "차분": {"voice": "Charon", "speed": 0.9},
    "거침": {"voice": "Charon", "speed": 1.05},
    "고상": {"voice": "Aoede",  "speed": 0.93},
    "신비": {"voice": "Aoede",  "speed": 0.88},
}

# ElevenLabs 기본 보이스 (eleven_multilingual_v2)
_ELEVENLABS_TONE_CONFIG: dict[str, dict] = {
    "활발": {"voice_id": "21m00Tcm4TlvDq8ikWAM", "speed": 1.15},  # Rachel (여)
    "냉정": {"voice_id": "pNInz6obpgDQGcFmaJgB", "speed": 0.92},  # Adam (남)
    "다정": {"voice_id": "21m00Tcm4TlvDq8ikWAM", "speed": 1.0},
    "병약": {"voice_id": "21m00Tcm4TlvDq8ikWAM", "speed": 0.87},
    "차분": {"voice_id": "pNInz6obpgDQGcFmaJgB", "speed": 0.9},
    "거침": {"voice_id": "pNInz6obpgDQGcFmaJgB", "speed": 1.05},
    "고상": {"voice_id": "21m00Tcm4TlvDq8ikWAM", "speed": 0.93},
    "신비": {"voice_id": "21m00Tcm4TlvDq8ikWAM", "speed": 0.88},
}
_ELEVENLABS_SAMPLE_RATE = 24000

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
_kokoro_model = None
_kokoro_lock = threading.Lock()
_chirp3_client = None
_chirp3_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tts")

# ── 인메모리 LRU 캐시 ─────────────────────────────────────────
_cache: dict[str, bytes] = {}
_CACHE_MAX = 256


def _get_kokoro_model():
    global _kokoro_model
    if _kokoro_model is not None:
        return _kokoro_model
    with _kokoro_lock:
        if _kokoro_model is not None:
            return _kokoro_model
        from kokoro_onnx import Kokoro
        from huggingface_hub import hf_hub_download
        logger.info("Kokoro TTS 모델 다운로드/로드 중...")
        onnx_path = hf_hub_download("hexgrad/Kokoro-82M", "kokoro-v1.0.onnx")
        voices_path = hf_hub_download("hexgrad/Kokoro-82M", "voices-v1.0.bin")
        _kokoro_model = Kokoro(onnx_path, voices_path)
        logger.info("Kokoro TTS 모델 로드 완료")
    return _kokoro_model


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
    if abs(pitch) >= 0.05:
        samples = _pitch_shift(samples, pitch)
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV")
    return buf.getvalue()


# ── Provider별 합성 함수 ──────────────────────────────────────

def _synthesize_kokoro_sync(text: str, tone: str, pitch: float, speed: float, lang: str) -> bytes:
    cfg = _TONE_CONFIG.get(tone, _TONE_CONFIG[_DEFAULT_TONE])
    effective_speed = float(cfg["speed"]) * float(speed)
    kokoro_lang = _LANG_MAP.get(lang, "ko")

    model = _get_kokoro_model()
    samples, sr = model.create(text, voice=cfg["voice"], speed=effective_speed, lang=kokoro_lang)
    return _finalize_wav(samples, sr, pitch)


def _synthesize_chirp3_sync(text: str, tone: str, pitch: float, speed: float, lang: str) -> bytes:
    from google.cloud import texttospeech

    cfg = _CHIRP3_TONE_CONFIG.get(tone, _CHIRP3_TONE_CONFIG[_DEFAULT_TONE])
    effective_speed = float(cfg["speed"]) * float(speed)
    lang_code = _CHIRP3_LANG_MAP.get(lang, "ko-KR")

    client = _get_chirp3_client()
    response = client.synthesize_speech(
        input=texttospeech.SynthesisInput(text=text),
        voice=texttospeech.VoiceSelectionParams(
            language_code=lang_code,
            name=f"{lang_code}-Chirp3-HD-{cfg['voice']}",
        ),
        audio_config=texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.LINEAR16,
            speaking_rate=effective_speed,
        ),
    )
    samples, sr = sf.read(io.BytesIO(response.audio_content), dtype="float32")
    return _finalize_wav(samples, sr, pitch)


def _synthesize_elevenlabs_sync(text: str, tone: str, pitch: float, speed: float, lang: str) -> bytes:
    import httpx
    from app.core.config import get_settings

    cfg = _ELEVENLABS_TONE_CONFIG.get(tone, _ELEVENLABS_TONE_CONFIG[_DEFAULT_TONE])
    effective_speed = max(0.7, min(1.2, float(cfg["speed"]) * float(speed)))
    settings = get_settings()

    response = httpx.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{cfg['voice_id']}",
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
    samples = np.frombuffer(response.content, dtype=np.int16).astype(np.float32) / 32768.0
    return _finalize_wav(samples, _ELEVENLABS_SAMPLE_RATE, pitch)


_PROVIDERS = {
    "kokoro": _synthesize_kokoro_sync,
    "chirp3": _synthesize_chirp3_sync,
    "elevenlabs": _synthesize_elevenlabs_sync,
}


def _cache_key(provider: str, text: str, tone: str, pitch: float, speed: float, lang: str) -> str:
    raw = f"{provider}|{text}|{tone}|{pitch:.2f}|{speed:.2f}|{lang}"
    return hashlib.sha256(raw.encode()).hexdigest()


class TTSService:
    async def synthesize(
        self,
        text: str,
        tone: str = "차분",
        pitch: float = 0.0,
        speed: float = 1.0,
        language: str = "ko",
    ) -> bytes:
        """WAV 바이트를 반환. 동일 파라미터 요청은 캐시에서 즉시 반환."""
        from app.core.config import get_settings
        provider = get_settings().tts_provider
        sync_fn = _PROVIDERS.get(provider, _synthesize_kokoro_sync)

        key = _cache_key(provider, text, tone, pitch, speed, language)
        if key in _cache:
            return _cache[key]

        loop = asyncio.get_event_loop()
        wav = await loop.run_in_executor(
            _executor,
            partial(sync_fn, text, tone, pitch, speed, language),
        )

        if len(_cache) >= _CACHE_MAX:
            del _cache[next(iter(_cache))]
        _cache[key] = wav
        return wav

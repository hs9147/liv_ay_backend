"""
TTS 합성 서비스 - Kokoro-82M ONNX 기반 (한국어 최적화)

모델 파일은 첫 호출 시 HuggingFace Hub에서 자동 다운로드됩니다.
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

# ── 톤 → 음성 파라미터 매핑 ──────────────────────────────────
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
_DEFAULT_TONE = "차분"

_LANG_MAP: dict[str, str] = {
    "ko": "ko",
    "en": "en-us",
    "ja": "ja",
    "zh": "cmn",
}

# ── 모델 싱글톤 (스레드 안전) ─────────────────────────────────
_model = None
_model_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tts")

# ── 인메모리 LRU 캐시 ─────────────────────────────────────────
_cache: dict[str, bytes] = {}
_CACHE_MAX = 256


def _get_model():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        from kokoro_onnx import Kokoro
        from huggingface_hub import hf_hub_download
        logger.info("Kokoro TTS 모델 다운로드/로드 중...")
        onnx_path = hf_hub_download("hexgrad/Kokoro-82M", "kokoro-v1.0.onnx")
        voices_path = hf_hub_download("hexgrad/Kokoro-82M", "voices-v1.0.bin")
        _model = Kokoro(onnx_path, voices_path)
        logger.info("Kokoro TTS 모델 로드 완료")
    return _model


def _pitch_shift(samples: np.ndarray, semitones: float) -> np.ndarray:
    """단순 선형 보간 피치 시프트 (소폭 길이 변화 허용)."""
    factor = 2.0 ** (semitones / 12.0)
    n_out = max(1, int(round(len(samples) / factor)))
    indices = np.linspace(0, len(samples) - 1, n_out)
    return np.interp(indices, np.arange(len(samples)), samples.astype(np.float32)).astype(np.float32)


def _synthesize_sync(text: str, tone: str, pitch: float, speed: float, lang: str) -> bytes:
    cfg = _TONE_CONFIG.get(tone, _TONE_CONFIG[_DEFAULT_TONE])
    effective_speed = float(cfg["speed"]) * float(speed)
    voice: str = cfg["voice"]
    kokoro_lang = _LANG_MAP.get(lang, "ko")

    model = _get_model()
    samples, sr = model.create(text, voice=voice, speed=effective_speed, lang=kokoro_lang)

    if abs(pitch) >= 0.05:
        samples = _pitch_shift(np.asarray(samples, dtype=np.float32), pitch)

    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV")
    return buf.getvalue()


def _cache_key(text: str, tone: str, pitch: float, speed: float, lang: str) -> str:
    raw = f"{text}|{tone}|{pitch:.2f}|{speed:.2f}|{lang}"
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
        key = _cache_key(text, tone, pitch, speed, language)
        if key in _cache:
            return _cache[key]

        loop = asyncio.get_event_loop()
        wav = await loop.run_in_executor(
            _executor,
            partial(_synthesize_sync, text, tone, pitch, speed, language),
        )

        if len(_cache) >= _CACHE_MAX:
            del _cache[next(iter(_cache))]
        _cache[key] = wav
        return wav

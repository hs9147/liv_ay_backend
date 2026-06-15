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
# Kokoro 한국어 보이스 (로컬 ONNX)
_KOKORO_VOICE: dict[str, str] = {"male": "km_jun", "female": "kf_bella"}

# fal.ai Kokoro 보이스 (언어별 모델, 한국어는 미지원이라 로컬 ONNX 유지)
_KOKORO_FAL_MODEL: dict[str, str] = {
    "en": "fal-ai/kokoro/american-english",
    "ja": "fal-ai/kokoro/japanese",
    "zh": "fal-ai/kokoro/mandarin-chinese",
}
_KOKORO_FAL_VOICE: dict[str, dict[str, str]] = {
    "en": {"male": "am_adam", "female": "af_bella"},
    "ja": {"male": "jm_kumo", "female": "jf_alpha"},
    "zh": {"male": "zm_yunjian", "female": "zf_xiaobei"},
}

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

def _synthesize_kokoro_sync(text: str, tone: str, pitch: float, speed: float, lang: str, gender: str, voice: str | None) -> bytes:
    tone_speed = _TONE_SPEED.get(tone, _TONE_SPEED[_DEFAULT_TONE])
    effective_speed = tone_speed * float(speed)

    fal_model = _KOKORO_FAL_MODEL.get(lang)
    if fal_model:
        from app.core.config import get_settings
        settings = get_settings()
        if settings.fal_api_key:
            return _synthesize_kokoro_fal_sync(text, effective_speed, pitch, lang, gender, voice, fal_model, settings.fal_api_key)

    kokoro_lang = _LANG_MAP.get(lang, "ko")
    voice = voice or _KOKORO_VOICE.get(gender, _KOKORO_VOICE["female"])

    model = _get_kokoro_model()
    samples, sr = model.create(text, voice=voice, speed=effective_speed, lang=kokoro_lang)
    return _finalize_wav(samples, sr, pitch)


def _synthesize_kokoro_fal_sync(text: str, effective_speed: float, pitch: float, lang: str, gender: str, voice: str | None, fal_model: str, fal_api_key: str) -> bytes:
    import httpx

    voice_name = voice or _KOKORO_FAL_VOICE[lang].get(gender, _KOKORO_FAL_VOICE[lang]["female"])
    response = httpx.post(
        f"https://fal.run/{fal_model}",
        headers={"Authorization": f"Key {fal_api_key}"},
        json={"prompt": text, "voice": voice_name, "speed": effective_speed},
        timeout=60.0,
    )
    response.raise_for_status()
    audio_url = response.json()["audio"]["url"]
    audio_resp = httpx.get(audio_url, timeout=30.0)
    audio_resp.raise_for_status()
    samples, sr = sf.read(io.BytesIO(audio_resp.content), dtype="float32")
    return _finalize_wav(samples, sr, pitch)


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


def _decode_mp3(mp3_bytes: bytes) -> tuple[np.ndarray, int]:
    """ffmpeg으로 MP3를 모노 PCM(float32)으로 디코딩."""
    import os
    import subprocess
    import tempfile

    import imageio_ffmpeg

    with tempfile.TemporaryDirectory() as tmpdir:
        mp3_path = os.path.join(tmpdir, "input.mp3")
        wav_path = os.path.join(tmpdir, "output.wav")
        with open(mp3_path, "wb") as f:
            f.write(mp3_bytes)

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-y", "-i", mp3_path, "-ac", "1", wav_path],
            capture_output=True,
        )
        if result.returncode != 0:
            raise ValueError(f"ffmpeg mp3 decode failed: {result.stderr.decode(errors='ignore')[:500]}")

        return sf.read(wav_path, dtype="float32")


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
        # ELEVENLABS_API_KEY 미설정 시 fal.ai의 eleven-v3 text-to-dialogue 엔드포인트로 대체
        voice_name = voice or _ELEVENLABS_FAL_VOICE.get(gender, _ELEVENLABS_FAL_VOICE["female"])
        response = httpx.post(
            "https://fal.run/fal-ai/elevenlabs/text-to-dialogue/eleven-v3",
            headers={"Authorization": f"Key {settings.fal_api_key}"},
            json={"inputs": [{"text": text, "voice": voice_name}]},
            timeout=60.0,
        )
        response.raise_for_status()
        audio_url = response.json()["audio"]["url"]
        audio_resp = httpx.get(audio_url, timeout=30.0)
        audio_resp.raise_for_status()
        samples, sr = _decode_mp3(audio_resp.content)
        return _finalize_wav(samples, sr, pitch)

    raise ValueError("ELEVENLABS_API_KEY 또는 FAL_API_KEY가 설정되지 않았습니다")


_PROVIDERS = {
    "kokoro": _synthesize_kokoro_sync,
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
        """WAV 바이트를 반환. 동일 파라미터 요청은 캐시에서 즉시 반환."""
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

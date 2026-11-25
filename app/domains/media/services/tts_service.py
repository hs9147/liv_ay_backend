"""
TTS 합성 서비스 - 멀티 provider (TTS_PROVIDER 환경변수로 선택)
  - chirp3:     Google Cloud Text-to-Speech Chirp 3 HD
  - elevenlabs: ElevenLabs API
  - self:       자체 음성 서버(어드민이 자체 모델을 켠 요청만, app.shared.self_model)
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
_chirp3_client = None
_chirp3_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=10, thread_name_prefix="tts")

# ── 인메모리 캐시 (프론트 수신 실패 시 재시도 대비) ──────────────
_cache: dict[str, bytes] = {}
_CACHE_MAX = 256

# ── 키별 비동기 락 ──────────────────────────────────────────────
_locks: dict[str, asyncio.Lock] = {}
_locks_lock = asyncio.Lock()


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


def _looks_like_container(raw: bytes) -> bool:
    """output_format=pcm_*를 요청해도 provider(특히 fal.ai 프록시)가 실제로는
    WAV/MP3/OGG 컨테이너를 돌려주는 경우가 있음. 이를 raw PCM으로 오인해 그대로
    int16 파싱하면 잡음(노이즈)으로 재생된다 — 매직 바이트로 미리 감지한다."""
    if raw[:4] == b"RIFF" or raw[:4] == b"OggS" or raw[:3] == b"ID3":
        return True
    return len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0


def _decode_pcm_response(raw: bytes, expected_sr: int) -> tuple[np.ndarray, int]:
    """provider 응답을 (samples, sample_rate)로 디코딩. 컨테이너 포맷이면 실제 포맷대로
    디코딩하고, 아니면 요청한 대로 raw PCM S16LE로 해석한다."""
    if _looks_like_container(raw):
        samples, sr = sf.read(io.BytesIO(raw), dtype="float32")
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        return samples, sr
    pcm_bytes = raw[: len(raw) - (len(raw) % 2)]
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    return samples, expected_sr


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
        samples, sr = _decode_pcm_response(response.content, _ELEVENLABS_SAMPLE_RATE)
        return _finalize_wav(samples, sr, pitch)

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
        samples, sr = _decode_pcm_response(audio_resp.content, _ELEVENLABS_SAMPLE_RATE)
        return _finalize_wav(samples, sr, pitch)

    raise ValueError("ELEVENLABS_API_KEY or FAL_API_KEY is not configured")


def _synthesize_self_sync(text: str, tone: str, pitch: float, speed: float, lang: str, gender: str, voice: str | None) -> bytes:
    """자체 음성(Mac mini의 Qwen3-TTS). 꺼져 있으면 그 언어의 평소 공급자로 읽는다.
    voice 자리에는 목소리 설명(instruct)이 온다."""
    from app.core.config import get_settings
    from app.shared.self_model import SelfModelUnavailable, speech_sync

    settings = get_settings()
    tone_speed = _TONE_SPEED.get(tone, _TONE_SPEED[_DEFAULT_TONE])
    try:
        raw = speech_sync(text, voice or settings.self_tts_instruct_female, tone_speed * float(speed), lang)
    except SelfModelUnavailable as e:
        logger.warning(f"Self TTS unavailable, falling back: {e}")
        fallback = getattr(settings, f"tts_provider_{lang}", None) or settings.tts_provider
        fallback_voice = getattr(settings, f"tts_voice_{lang}_{gender}", None)
        return _PROVIDERS.get(fallback, _synthesize_chirp3_sync)(text, tone, pitch, speed, lang, gender, fallback_voice)
    samples, sr = _decode_pcm_response(raw, 24000)
    return _finalize_wav(samples, sr, pitch)


_PROVIDERS = {
    "chirp3": _synthesize_chirp3_sync,
    "elevenlabs": _synthesize_elevenlabs_sync,
    "self": _synthesize_self_sync,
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
        # 어드민이 자체 모델을 켰으면 자체 음성으로(캐시 키도 따로라 일반 사용자 캐시와 안 섞인다)
        from app.shared.self_model import self_model_requested
        if self_model_requested() and settings.self_tts_url:
            provider = "self"
            voice = getattr(settings, f"self_tts_instruct_{gender}")
        key = _cache_key(provider, text, tone, pitch, speed, language, gender, voice)
        return provider, gender, pitch, voice, key

    @staticmethod
    def get_cache_key(
        text: str,
        tone: str = "차분",
        pitch: float = 0.0,
        speed: float = 1.0,
        language: str = "ko",
        gender: str = "female",
        age_group: str = _DEFAULT_AGE_GROUP,
    ) -> str:
        """외부에서 캐시 키를 조회할 수 있도록 노출."""
        _, _, _, _, key = TTSService._resolve_params(
            text, tone, pitch, speed, language, gender, age_group
        )
        return key

    @staticmethod
    def is_cached_by_key(key: str) -> bool:
        """캐시 키를 통해 캐싱 여부 확인."""
        return key in _cache

    @staticmethod
    async def get_lock(key: str) -> asyncio.Lock:
        """캐시 키별 비동기 락을 조회하거나 생성."""
        async with _locks_lock:
            if key not in _locks:
                _locks[key] = asyncio.Lock()
            return _locks[key]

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

    async def synthesize_by_key(
        self,
        key: str,
        text: str,
        tone: str = "차분",
        pitch: float = 0.0,
        speed: float = 1.0,
        language: str = "ko",
        gender: str = "female",
        age_group: str = _DEFAULT_AGE_GROUP,
    ) -> bytes:
        """이미 계산된 캐시 키를 활용해 합성을 수행 (이미 락 안에서 호출됨을 가정)."""
        if key in _cache:
            return _cache[key]

        provider, gender, pitch, voice, _ = self._resolve_params(
            text, tone, pitch, speed, language, gender, age_group,
        )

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
        key = self.get_cache_key(text, tone, pitch, speed, language, gender, age_group)
        async with await self.get_lock(key):
            return await self.synthesize_by_key(
                key, text, tone, pitch, speed, language, gender, age_group
            )

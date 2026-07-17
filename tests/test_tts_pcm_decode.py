import io
import numpy as np
import soundfile as sf

from app.domains.media.services.tts_service import _decode_pcm_response, _looks_like_container


def _wav_bytes(samples: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV")
    return buf.getvalue()


def test_raw_pcm_is_decoded_as_int16():
    original = np.array([0.5, -0.5, 0.25], dtype=np.float32)
    pcm_bytes = (original * 32768.0).astype(np.int16).tobytes()

    samples, sr = _decode_pcm_response(pcm_bytes, expected_sr=24000)

    assert sr == 24000
    np.testing.assert_allclose(samples, original, atol=1e-3)


def test_odd_length_pcm_drops_trailing_byte():
    pcm_bytes = np.array([100, -100], dtype=np.int16).tobytes() + b"\x01"

    samples, sr = _decode_pcm_response(pcm_bytes, expected_sr=24000)

    assert sr == 24000
    assert len(samples) == 2


def test_wav_container_is_detected_and_decoded_by_actual_sample_rate():
    # provider가 pcm_24000을 요청받고도 실제로는 44100Hz WAV를 반환하는 경우를 재현.
    # raw PCM으로 오인해 24000Hz로 해석하면 잡음(피치/속도 왜곡)이 발생한다.
    original = np.array([0.1, 0.2, -0.3, 0.4], dtype=np.float32)
    wav_bytes = _wav_bytes(original, sr=44100)

    assert _looks_like_container(wav_bytes) is True
    samples, sr = _decode_pcm_response(wav_bytes, expected_sr=24000)

    assert sr == 44100
    np.testing.assert_allclose(samples, original, atol=1e-3)


def test_mp3_magic_bytes_detected_as_container():
    id3_prefixed = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 20
    frame_sync = b"\xff\xfb\x90\x00" + b"\x00" * 20

    assert _looks_like_container(id3_prefixed) is True
    assert _looks_like_container(frame_sync) is True


def test_plain_pcm_bytes_not_misdetected_as_container():
    pcm_bytes = np.array([1, 2, 3, 4], dtype=np.int16).tobytes()
    assert _looks_like_container(pcm_bytes) is False

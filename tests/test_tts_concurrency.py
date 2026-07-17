import asyncio
from unittest.mock import MagicMock, patch
import pytest

from app.domains.media.services.tts_service import TTSService, _cache


@pytest.mark.asyncio
async def test_tts_concurrency_locks():
    # 캐시 초기화
    _cache.clear()

    tts = TTSService()

    # 합성 동기 함수를 모의(mock)하여 호출 횟수를 기록
    # _PROVIDERS 딕셔너리에 가짜 합성기 등록
    mock_synthesize = MagicMock(return_value=b"fake_wav_audio_data")

    # elevenlabs, chirp3 프로바이더 모두 mock으로 패치
    with patch("app.domains.media.services.tts_service._PROVIDERS", {"mock_provider": mock_synthesize}), \
         patch("app.core.config.get_settings") as mock_settings:

        # 설정을 mock하여 mock_provider를 사용하도록 강제
        settings_instance = MagicMock()
        settings_instance.tts_provider = "mock_provider"
        settings_instance.tts_provider_ko = "mock_provider"
        mock_settings.return_value = settings_instance

        # 동시에 5개의 TTS 요청 수행
        tasks = []
        for _ in range(5):
            tasks.append(
                tts.synthesize(
                    text="테스트 문장입니다.",
                    tone="차분",
                    pitch=0.0,
                    speed=1.0,
                    language="ko",
                    gender="female",
                    age_group="성인",
                )
            )

        # 5개 요청 동시 대기
        results = await asyncio.gather(*tasks)

        # 1. 5개 요청의 결과물이 모두 정상적인 가짜 오디오 데이터인지 검증
        for res in results:
            assert res == b"fake_wav_audio_data"

        # 2. 실제로 외부 합성이 진행된 것은 단 1회여야 함 (나머지 4회는 캐시/락 대기 후 반환)
        assert mock_synthesize.call_count == 1

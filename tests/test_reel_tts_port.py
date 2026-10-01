import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.shared import reel_tts


class ReelTTSPortTests(unittest.TestCase):
    def test_unconfigured_port_fails_explicitly(self):
        with patch.object(reel_tts, "_synthesizer", None):
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                asyncio.run(reel_tts.synthesize_reel_speech(text="hello"))

    def test_registered_provider_preserves_parameters_and_wav(self):
        provider = AsyncMock(return_value=b"RIFF-test-wav")
        params = dict(text="hello", language="ko", tone="calm", pitch=1.0,
                      speed=0.9, gender="male", age_group="성인")
        with patch.object(reel_tts, "_synthesizer", None):
            reel_tts.register_reel_synthesizer(provider)
            result = asyncio.run(reel_tts.synthesize_reel_speech(**params))
        self.assertEqual(result, b"RIFF-test-wav")
        provider.assert_awaited_once_with(**params)

    def test_provider_error_is_not_hidden(self):
        provider = AsyncMock(side_effect=ValueError("provider failed"))
        with patch.object(reel_tts, "_synthesizer", provider):
            with self.assertRaisesRegex(ValueError, "provider failed"):
                asyncio.run(reel_tts.synthesize_reel_speech(text="hello"))

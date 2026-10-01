"""Studio reel speech port; media implementation is wired by the entrypoint."""
from typing import Awaitable, Callable

Synthesizer = Callable[..., Awaitable[bytes]]
_synthesizer: Synthesizer | None = None


def register_reel_synthesizer(synthesizer: Synthesizer) -> None:
    global _synthesizer
    _synthesizer = synthesizer


async def synthesize_reel_speech(**kwargs) -> bytes:
    if _synthesizer is None:
        raise RuntimeError("Reel TTS synthesizer is not configured")
    return await _synthesizer(**kwargs)

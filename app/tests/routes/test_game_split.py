import pytest
import json
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.game_split import OutputMode, SplitStreamPacket, ChoiceOutput, StatusOutput
from app.shared.context_builder import ContextBuilder


def test_split_models_and_enums():
    packet = SplitStreamPacket(
        sessionId="sess_123",
        turnId="turn_456",
        outputMode=OutputMode.SITUATION,
        status="streaming",
        delta="The dragon roars.",
    )
    dumped = packet.model_dump_json()
    parsed = json.loads(dumped)
    assert parsed["sessionId"] == "sess_123"
    assert parsed["turnId"] == "turn_456"
    assert parsed["outputMode"] == "SITUATION"
    assert parsed["status"] == "streaming"
    assert parsed["delta"] == "The dragon roars."


def test_prompt_prefix_uniformity():
    builder = ContextBuilder()
    chars = [{"character_id": "c1", "name": "Hero"}]
    bg = {"world_setting": "Fantasy realm"}
    layer2 = {"turn_count": 2, "world_state": {"active_event_ids": []}}

    modes = [OutputMode.OUTCOME, OutputMode.SITUATION, OutputMode.DIALOG, OutputMode.CHOICE, OutputMode.STATUS]
    prompts = {}
    for m in modes:
        sys_p, user_msg = builder.build_split_prompt(
            output_mode=m,
            characters=chars,
            background=bg,
            is_adult=False,
            layer2_state=layer2,
            game_language="ko",
        )
        prompts[m] = user_msg

    # Verify that all prompts share the exact same prefix up to the OUTPUT_MODE line
    prefix_0 = prompts[OutputMode.OUTCOME].split("OUTPUT_MODE=")[0]
    for m in modes:
        prefix_m = prompts[m].split("OUTPUT_MODE=")[0]
        assert prefix_m == prefix_0, f"Prompt prefix for {m} differs from base prefix!"
        assert f"OUTPUT_MODE={m.value}" in prompts[m]


@pytest.mark.asyncio
async def test_vertex_ai_stream_situation():
    from app.shared.vertex_ai_service import VertexAIService

    service = VertexAIService()
    with patch("app.shared.vertex_ai_service._ensure_genai_init") as mock_init, \
         patch("app.shared.vertex_ai_service.get_settings") as mock_settings:
        
        mock_client = MagicMock()
        mock_init.return_value = mock_client
        mock_settings.return_value.ai_model_gameplay = "gemini-2.5-flash"
        mock_settings.return_value.vertex_ai_model = "gemini-2.5-flash"

        chunk1 = MagicMock()
        chunk1.text = "Hello "
        chunk1.usage_metadata = None

        chunk2 = MagicMock()
        chunk2.text = "world!"
        chunk2.usage_metadata = None

        async def async_generator():
            yield chunk1
            yield chunk2

        mock_client.aio.models.generate_content_stream.return_value = async_generator()

        chunks = []
        final_result = None
        async for delta, res in service.stream_situation("sys", "user"):
            if delta:
                chunks.append(delta)
            if res:
                final_result = res

        assert chunks == ["Hello ", "world!"]
        assert final_result[0] == "Hello world!"

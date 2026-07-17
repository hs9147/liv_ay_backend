"""moderation_service 판정/fail-open/채팅 마스킹 동작 테스트"""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.domains.trust.services.moderation_service import (
    MASKED_MESSAGE, ModerationResult, check_text, moderate, review_chat_message,
)


def _mock_client(response_text: str):
    """generate_content가 주어진 텍스트를 반환하는 genai 클라이언트 목."""
    response = MagicMock()
    response.text = response_text
    response.usage_metadata = None
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=response)
    return client


def _verdict(prohibited=False, harmful=False, categories=None, reason="r"):
    return json.dumps({
        "prohibited": prohibited, "harmful": harmful,
        "categories": categories or [], "reason": reason,
    })


@pytest.mark.asyncio
async def test_moderate_allows_clean_text():
    with patch("app.shared.vertex_ai_service._ensure_genai_init",
               return_value=_mock_client(_verdict())):
        result = await moderate("안녕하세요", "chat")
    assert result.allowed is True
    assert result.error is False


@pytest.mark.asyncio
async def test_moderate_blocks_harmful_text():
    client = _mock_client(_verdict(harmful=True, categories=["hate_harassment"]))
    with patch("app.shared.vertex_ai_service._ensure_genai_init", return_value=client):
        result = await moderate("some hateful text", "chat")
    assert result.allowed is False
    assert result.categories == ["hate_harassment"]


@pytest.mark.asyncio
async def test_moderate_blocks_prohibited_even_in_adult_mode():
    client = _mock_client(_verdict(prohibited=True, categories=["sexual_minors"]))
    with patch("app.shared.vertex_ai_service._ensure_genai_init", return_value=client):
        result = await moderate("...", "custom_text", is_adult=True)
    assert result.allowed is False
    assert result.prohibited is True


@pytest.mark.asyncio
async def test_moderate_passes_adult_mode_flag_to_prompt():
    client = _mock_client(_verdict())
    with patch("app.shared.vertex_ai_service._ensure_genai_init", return_value=client):
        await moderate("text", "custom_text", is_adult=True)
    user_message = client.aio.models.generate_content.call_args.kwargs["contents"]
    assert "[Adult mode] on" in user_message


@pytest.mark.asyncio
async def test_moderate_fails_open_on_ai_error():
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(side_effect=RuntimeError("boom"))
    with patch("app.shared.vertex_ai_service._ensure_genai_init", return_value=client):
        result = await moderate("text", "chat")
    assert result.allowed is True
    assert result.error is True


@pytest.mark.asyncio
async def test_moderate_fails_open_on_timeout():
    async def slow_call(**kwargs):
        await asyncio.sleep(0.5)

    client = MagicMock()
    client.aio.models.generate_content = slow_call
    with patch("app.shared.vertex_ai_service._ensure_genai_init", return_value=client), \
         patch("app.domains.trust.services.moderation_service.MODERATION_TIMEOUT_SECONDS", 0.01):
        result = await moderate("text", "chat")
    assert result.allowed is True
    assert result.error is True


@pytest.mark.asyncio
async def test_moderate_fails_open_on_unparseable_response():
    with patch("app.shared.vertex_ai_service._ensure_genai_init",
               return_value=_mock_client("not json at all")):
        result = await moderate("text", "chat")
    assert result.allowed is True
    assert result.error is True


@pytest.mark.asyncio
async def test_moderate_empty_text_allowed_without_ai_call():
    with patch("app.shared.vertex_ai_service._ensure_genai_init") as init:
        result = await moderate("  ", "chat")
    assert result.allowed is True
    init.assert_not_called()


@pytest.mark.asyncio
async def test_check_text_writes_moderation_log():
    db = MagicMock()
    with patch("app.domains.trust.services.moderation_service.moderate",
               new=AsyncMock(return_value=ModerationResult(allowed=False, categories=["sexual"]))), \
         patch("app.shared.monitor_service.MonitorService"):
        result = await check_text(db, "uid1", "chat", "bad text")
    assert result.allowed is False
    assert db.collection.call_args_list[0][0][0] == "moderation_logs"
    log_doc = db.collection.return_value.document.return_value.set.call_args[0][0]
    assert log_doc["uid"] == "uid1"
    assert log_doc["surface"] == "chat"
    assert log_doc["allowed"] is False
    assert log_doc["text_preview"] == "bad text"


@pytest.mark.asyncio
async def test_review_chat_message_masks_and_bans_on_block():
    db = MagicMock()
    blocked = ModerationResult(allowed=False, categories=["hate_harassment"])
    with patch("app.domains.trust.services.moderation_service.check_text",
               new=AsyncMock(return_value=blocked)), \
         patch("app.domains.trust.services.report_service.record_safety_ban") as ban:
        await review_chat_message(db, "uid1", "inst1", "msg1", "bad text")
    update = (db.collection.return_value.document.return_value
              .collection.return_value.document.return_value.update)
    update.assert_called_once()
    assert update.call_args[0][0]["content"] == MASKED_MESSAGE
    assert update.call_args[0][0]["moderated"] is True
    ban.assert_called_once_with(db, "uid1")


@pytest.mark.asyncio
async def test_review_chat_message_leaves_message_on_allow_and_error():
    for result in (ModerationResult(allowed=True),
                   ModerationResult(allowed=True, error=True)):
        db = MagicMock()
        with patch("app.domains.trust.services.moderation_service.check_text",
                   new=AsyncMock(return_value=result)), \
             patch("app.domains.trust.services.report_service.record_safety_ban") as ban:
            await review_chat_message(db, "uid1", "inst1", "msg1", "text")
        update = (db.collection.return_value.document.return_value
                  .collection.return_value.document.return_value.update)
        update.assert_not_called()
        ban.assert_not_called()

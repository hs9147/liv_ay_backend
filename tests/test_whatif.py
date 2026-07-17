"""What if / 속편 작성 서비스 단위 테스트."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.errors import AppError, AppPermissionError
from app.domains.game.services.whatif_service import WhatIfService


def _doc(exists, data=None):
    d = MagicMock()
    d.exists = exists
    d.to_dict.return_value = data or {}
    return d


def _service(pub, priv):
    db = MagicMock()
    svc = WhatIfService(db)
    pub_ref = MagicMock()
    pub_ref.get.return_value = _doc(pub is not None, pub)
    priv_ref = MagicMock()
    priv_ref.get.return_value = _doc(priv is not None, priv)
    svc._pub_ref = MagicMock(return_value=pub_ref)
    svc._priv_ref = MagicMock(return_value=priv_ref)
    svc._delete_scene_chunks = MagicMock()
    svc._log = MagicMock()
    return svc, pub_ref, priv_ref


PUB = {"author_uid": "u1", "status": "saved", "synopsis": "원본 시놉시스", "game_language": "ko"}


@pytest.mark.asyncio
async def test_rebuild_events_applies_modify_remove_add_and_keeps_content_events_intact():
    priv = {
        "events": [
            {"event_id": "ev1", "name": "사건1", "description": "d1"},
            {"event_id": "ev2", "name": "사건2", "description": "d2"},
        ],
        "scenes": [
            {"scene_id": "s1", "event_id": "ev1"},
            {"scene_id": "s2", "event_id": "ev2"},
        ],
    }
    svc, _, priv_ref = _service(PUB, priv)
    ai = ({
        "modified_events": [{"event_id": "ev1", "name": "수정된 사건1", "description": "nd1"}],
        "removed_event_ids": ["ev2"],
        "new_events": [{"name": "신규사건", "description": "nd"}],
    }, 2.0)
    with patch.object(svc, "_ai_json", new=AsyncMock(return_value=ai)):
        result = await svc.rebuild_events("u1", "c1", "설정을 SF로 바꿔줘")

    assert result == {"content_id": "c1", "modified": ["수정된 사건1"], "removed": ["사건2"], "added": ["신규사건"]}
    saved = priv_ref.update.call_args.args[0]
    ids = [e["event_id"] for e in saved["events"]]
    assert ids == ["ev1", "whatif_ev_3"]           # ev2 제거, 신규 추가
    assert saved["events"][0]["name"] == "수정된 사건1"
    assert saved["scenes"] == [{"scene_id": "s1", "event_id": "ev1"}]  # ev2 장면 제거
    svc._delete_scene_chunks.assert_called_once()
    assert "whatif_draft" in saved


@pytest.mark.asyncio
async def test_registered_content_is_duplicated_and_worked_on_copy():
    """등록된 콘텐츠는 복제본(draft)에서 진행 — 원본 id가 아닌 복제 id 반환·기록."""
    locked_pub = {**PUB, "status": "registered", "is_registered": True}
    copy_pub = {**PUB, "status": "draft"}
    priv = {"events": [{"event_id": "ev1", "name": "사건1", "description": "d1"}],
            "scenes": [{"scene_id": "s1", "event_id": "ev1"}]}

    db = MagicMock()
    svc = WhatIfService(db)
    # content_id에 따라 다른 문서 반환: 원본은 locked, 복제본은 draft
    def pub_ref(cid):
        ref = MagicMock()
        ref.get.return_value = _doc(True, locked_pub if cid == "c1" else copy_pub)
        return ref
    def priv_ref(cid):
        ref = MagicMock()
        ref.get.return_value = _doc(True, priv)
        return ref
    svc._pub_ref = MagicMock(side_effect=pub_ref)
    svc._priv_ref = MagicMock(side_effect=priv_ref)
    svc._delete_scene_chunks = MagicMock()
    svc._log = MagicMock()

    ai = ({"modified_events": [], "removed_event_ids": [], "new_events": []}, 1.0)
    with patch.object(svc, "_ai_json", new=AsyncMock(return_value=ai)), \
         patch("app.domains.content.services.content_service.ContentService.duplicate_content",
               return_value={"content_id": "c1_copy", "title": "t (복사본)", "status": "draft"}) as dup:
        result = await svc.rebuild_events("u1", "c1", "설정 변경")

    dup.assert_called_once_with("u1", "c1")
    assert result["content_id"] == "c1_copy"   # 복제본에서 진행


@pytest.mark.asyncio
async def test_registered_duplicate_slot_full_raises():
    """슬롯이 없으면 복제(duplicate_content)가 오류 → whatif도 실패."""
    svc, _, _ = _service({**PUB, "status": "registered", "is_registered": True}, {"events": []})
    with patch("app.domains.content.services.content_service.ContentService.duplicate_content",
               side_effect=AppError("CONTENT_SLOT_LIMIT_REACHED")):
        with pytest.raises(AppError) as exc:
            await svc.rebuild_events("u1", "c1", "x")
    assert exc.value.code == "CONTENT_SLOT_LIMIT_REACHED"


@pytest.mark.asyncio
async def test_non_owner_rejected():
    svc, _, _ = _service({**PUB, "author_uid": "other"}, {"events": []})
    with pytest.raises(AppPermissionError):
        await svc.rebuild_events("u1", "c1", "x")


@pytest.mark.asyncio
async def test_rewrite_story_requires_draft():
    svc, _, _ = _service(PUB, {"events": [], "scenes": []})  # whatif_draft 없음
    with pytest.raises(AppError) as exc:
        await svc.rewrite_story("u1", "c1")
    assert exc.value.code == "WHATIF_DRAFT_REQUIRED"


@pytest.mark.asyncio
async def test_rewrite_story_updates_synopsis_and_scene_summaries():
    priv = {
        "whatif_draft": {"change_request": "SF로"},
        "scenes": [{"scene_id": "s1", "summary": "옛 요약"}, {"scene_id": "s2", "summary": "옛 요약2"}],
    }
    svc, pub_ref, priv_ref = _service(PUB, priv)
    ai = ({"synopsis": "새 시놉시스", "scene_summaries": {"s1": "새 요약"}}, 1.0)
    with patch.object(svc, "_ai_json", new=AsyncMock(return_value=ai)):
        result = await svc.rewrite_story("u1", "c1")

    assert result == {"content_id": "c1", "synopsis_rewritten": True, "scenes_rewritten": 1}
    assert pub_ref.update.call_args.args[0]["synopsis"] == "새 시놉시스"
    scenes = priv_ref.update.call_args.args[0]["scenes"]
    assert scenes[0]["summary"] == "새 요약" and scenes[1]["summary"] == "옛 요약2"


@pytest.mark.asyncio
async def test_write_sequel_replaces_events_uploads_context_clears_scenes():
    priv = {
        "characters": [{"static": {"name": "주인공", "personality": "용감"}}],
        "events": [{"name": "전작 사건", "description": "결말"}],
        "scenes": [{"scene_id": "s1"}],
    }
    svc, pub_ref, priv_ref = _service(PUB, priv)
    ai = ({
        "synopsis": "속편 시놉시스",
        "story_text": "이어지는 이야기...",
        "events": [{"name": "속편 사건1", "description": "d"}],
    }, 3.0)
    with patch.object(svc, "_ai_json", new=AsyncMock(return_value=ai)), \
         patch("app.domains.content.services.content_service.ContentService._upload_context_to_storage",
               return_value="gs://bucket/contents/u1/c1/context.txt") as up:
        result = await svc.write_sequel("u1", "c1", "10년 후 이야기")

    assert result["events_created"] == 1
    up.assert_called_once()
    saved = priv_ref.update.call_args.args[0]
    assert saved["scenes"] == []                     # 장면 비움
    assert saved["events"][0]["event_id"] == "sequel_ev_1"
    assert saved["context_storage_url"].startswith("gs://")
    assert pub_ref.update.call_args.args[0]["synopsis"] == "속편 시놉시스"

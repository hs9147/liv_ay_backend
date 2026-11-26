"""NSFW 필터를 해제한 사용자는 모더레이션(안전 호출)을 부르지 않는다."""
import asyncio

import pytest

from app.shared import moderation_service as ms


def _db(mocker, user: dict):
    db = mocker.Mock()
    db.collection.return_value.document.return_value.get.return_value.to_dict.return_value = user
    return db


@pytest.mark.parametrize("user,expected", [
    ({"is_adult_verified": True, "nsfw_enabled": True}, True),
    ({"is_adult_verified": True, "nsfw_enabled": False}, False),
    ({"is_adult_verified": False, "nsfw_enabled": True}, False),   # 인증 없이 켠 값은 무시
    ({}, False),
])
def test_nsfw_unfiltered(mocker, user, expected):
    assert ms.nsfw_unfiltered(_db(mocker, user), "u") is expected


def test_media_prompt_moderation_skipped_when_unfiltered(mocker):
    from app.domains.media.services.image_gen_service import ImageGenService
    svc = ImageGenService.__new__(ImageGenService)
    svc.db = _db(mocker, {"is_adult_verified": True, "nsfw_enabled": True})
    check = mocker.patch("app.shared.moderation_service.check_text")
    asyncio.run(svc._assert_prompt_moderation("u", "c", "prompt", is_adult=False))
    check.assert_not_called()


def test_media_prompt_moderation_runs_when_filtered(mocker):
    from app.domains.media.services.image_gen_service import ImageGenService
    svc = ImageGenService.__new__(ImageGenService)
    svc.db = _db(mocker, {"is_adult_verified": True, "nsfw_enabled": False})
    check = mocker.patch("app.shared.moderation_service.check_text",
                         mocker.AsyncMock(return_value=mocker.Mock(allowed=True, error=None)))
    asyncio.run(svc._assert_prompt_moderation("u", "c", "prompt", is_adult=False))
    check.assert_awaited_once()


def test_play_free_text_skips_safety_call_when_unfiltered(mocker):
    from app.domains.play import routes
    db = _db(mocker, {"is_adult_verified": True, "nsfw_enabled": True})
    deps = routes.production_wiring(db)
    check = mocker.patch("app.shared.moderation_service.check_text")
    assert asyncio.run(deps["moderate"]("u", "자유 행동", "c")) is True
    check.assert_not_called()


@pytest.mark.parametrize("members,unfiltered,expected", [
    (["u1"], {"u1"}, True),
    (["u1", "u2"], {"u1"}, False),        # 한 명이라도 필터를 켰으면 안전 설정 유지
    (["u1", "u2"], {"u1", "u2"}, True),
    (["u1"], set(), False),
])
def test_scene_media_relaxes_only_when_whole_table_unfiltered(mocker, members, unfiltered, expected):
    from app.domains.media.services import play_scene_media as psm
    session = {"members": members, "content_id": "c", "present": [], "is_adult": False,
               "last_scene": {"narration": "밤", "dialogue": []}}
    mocker.patch.object(psm, "FirestoreSessionRepo").return_value.get.return_value = session
    store = mocker.Mock(get=mocker.AsyncMock(return_value=[]))
    mocker.patch.object(psm, "get_canon_store", return_value=store)
    mocker.patch.object(psm, "build_canon_media").return_value.get_many.return_value = {}
    mocker.patch.object(psm, "nsfw_unfiltered", side_effect=lambda db, uid: uid in unfiltered)
    out = asyncio.run(psm.play_scene_inputs(mocker.Mock(), "u1", "s"))
    assert out["is_adult"] is expected


def test_cover_is_author_only(mocker):
    from app.core.errors import AppPermissionError
    from app.domains.media.services.image_gen_service import ImageGenService
    svc = ImageGenService.__new__(ImageGenService)
    docs = {"contents_private": {"x": 1}, "contents_public": {"author_uid": "owner"}}
    db = mocker.Mock()
    db.collection.side_effect = lambda name: mocker.Mock(document=lambda _id: mocker.Mock(
        get=lambda: mocker.Mock(exists=True, to_dict=lambda: docs[name])))
    svc.db = db
    with pytest.raises(AppPermissionError):
        asyncio.run(svc.generate_cover("someone_else", "c", []))

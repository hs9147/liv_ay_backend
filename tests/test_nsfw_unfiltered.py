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

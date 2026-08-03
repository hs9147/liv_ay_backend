"""load_content: 두 문서를 한 번에 가져오되 반환 순서에 의존하지 않는다."""
from unittest.mock import MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.content.services.content_helpers import load_content


def _snap(collection: str, data: dict | None):
    s = MagicMock()
    s.reference.parent.id = collection
    s.exists = data is not None
    s.to_dict.return_value = data
    return s


def _db(snaps):
    db = MagicMock()
    db.get_all.return_value = iter(snaps)
    return db


@pytest.mark.parametrize("reverse", [False, True])
def test_order_independent(reverse):
    snaps = [_snap("contents_public", {"title": "T"}),
             _snap("contents_private", {"context_storage_url": ""})]
    if reverse:
        snaps.reverse()
    with patch("app.domains.content.services.content_service._download_context_cached",
               return_value=""):
        pub, priv = load_content(_db(snaps), "c1")
    assert pub["title"] == "T"
    assert priv["context"] == ""


def test_single_round_trip():
    db = _db([_snap("contents_public", {}), _snap("contents_private", {})])
    with patch("app.domains.content.services.content_service._download_context_cached",
               return_value=""):
        load_content(db, "c1")
    db.get_all.assert_called_once()
    assert len(db.get_all.call_args[0][0]) == 2


def test_missing_public_raises():
    with pytest.raises(AppError):
        load_content(_db([_snap("contents_private", {})]), "c1")


def test_missing_private_raises():
    with pytest.raises(AppError):
        load_content(_db([_snap("contents_public", {})]), "c1")


def test_deleted_content_hidden():
    snaps = [_snap("contents_public", {"is_deleted": True}), _snap("contents_private", {})]
    with pytest.raises(AppError):
        load_content(_db(snaps), "c1")

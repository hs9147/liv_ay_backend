"""저작권 우려 공개 보류: publish_content 차단 검증."""
import pytest
from unittest.mock import MagicMock

from app.core.errors import AppError
from app.domains.content.services.content_service import ContentService


def _service_with_pub(pub_data: dict):
    db = MagicMock()
    users_doc = MagicMock()
    users_doc.to_dict.return_value = {"creator_grade": {"grade": "creator"}}
    db.collection.return_value.document.return_value.get.return_value = users_doc
    svc = ContentService(db)
    pub_ref = MagicMock()
    pub_doc = MagicMock()
    pub_doc.exists = True
    pub_doc.to_dict.return_value = pub_data
    pub_ref.get.return_value = pub_doc
    svc._pub_ref = MagicMock(return_value=pub_ref)
    return svc, pub_ref


def test_publish_blocked_when_copyright_hold():
    svc, _ = _service_with_pub(
        {"author_uid": "u1", "is_published": False, "eval_score": 90, "copyright_hold": True}
    )
    with pytest.raises(AppError) as exc:
        svc.publish_content("c1", "u1")
    assert exc.value.code == "COPYRIGHT_HOLD_ACTIVE"


def test_publish_ok_when_no_hold():
    svc, pub_ref = _service_with_pub(
        {"author_uid": "u1", "is_published": False, "eval_score": 90}
    )
    result = svc.publish_content("c1", "u1")
    assert result["content_id"] == "c1"
    assert pub_ref.update.call_args.args[0]["is_published"] is True

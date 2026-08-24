import pytest
from fastapi.testclient import TestClient
from app.entrypoints.app_api import app
from app.core.dependencies import get_current_user

client = TestClient(app)

def override_get_current_user():
    class DummyUser:
        uid = "test_user_id"
    return DummyUser()

@pytest.fixture(autouse=True)
def setup_dependencies():
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.clear()

def test_apply_media_value_error_handling(mocker):
    # Mock firebase initialization to avoid initialization errors
    mocker.patch("app.core.firebase.init_firebase")
    mocker.patch("app.domains.media.routes.media.get_db")

    # ImageGenService is imported directly locally inside the function
    # `from app.domains.media.services.image_gen_service import ImageGenService`
    # so we must patch it at its origin
    mock_svc_cls = mocker.patch("app.domains.media.services.image_gen_service.ImageGenService")
    mock_svc_instance = mock_svc_cls.return_value

    err = ValueError("Regular ValueError")
    mock_svc_instance.apply_media.side_effect = err

    # Note the URL uses /api/v1 due to main.py app.include_router prefix
    response = client.post("/api/v1/media/test_media_id/apply", json={})

    assert response.status_code == 400
    assert response.json()["detail"] == "Regular ValueError"


# ── 표식본 요청 (다운로드용) ──────────────────────────────────────
#
# 여기서 굽지 않는다는 것이 이 경로의 요점이다. 인코딩이 요청 안에서 돌면 이
# 서비스(512Mi·CPU 1·동시 80)가 두 건에 넘어간다.

def _media_doc(mocker, data):
    db = mocker.MagicMock()
    doc = db.collection.return_value.document.return_value.get.return_value
    doc.exists = data is not None
    doc.to_dict.return_value = data
    return db


def test_표식본_요청은_접수만_하고_202를_준다(mocker):
    mocker.patch("app.core.firebase.init_firebase")
    db = _media_doc(mocker, {"uid": "test_user_id", "type": "video", "url": "https://x/v.mp4"})
    mocker.patch("app.domains.media.routes.media.get_db", return_value=db)
    svc = mocker.patch("app.domains.media.routes.media.StampedMediaService").return_value
    svc.request.return_value = {"status": "pending", "url": None}

    res = client.post("/api/v1/media/vid1/stamped")

    assert res.status_code == 202
    assert res.json()["status"] == "pending"


def test_이미_구운_것은_200으로_바로_준다(mocker):
    mocker.patch("app.core.firebase.init_firebase")
    db = _media_doc(mocker, {"uid": "test_user_id", "type": "video", "url": "https://x/v.mp4"})
    mocker.patch("app.domains.media.routes.media.get_db", return_value=db)
    svc = mocker.patch("app.domains.media.routes.media.StampedMediaService").return_value
    svc.request.return_value = {"status": "ready", "url": "https://cdn/s.mp4"}

    res = client.post("/api/v1/media/vid1/stamped")

    assert res.status_code == 200
    assert res.json()["url"] == "https://cdn/s.mp4"


def test_남의_미디어는_표식본을_못_받는다(mocker):
    mocker.patch("app.core.firebase.init_firebase")
    db = _media_doc(mocker, {"uid": "someone_else", "type": "video", "url": "https://x/v.mp4"})
    mocker.patch("app.domains.media.routes.media.get_db", return_value=db)

    res = client.post("/api/v1/media/vid1/stamped")

    assert res.status_code == 403


def test_이미지에는_이_경로를_쓰지_않는다(mocker):
    """이미지는 앱이 저장하는 순간 기기에서 새긴다 — 서버가 구울 일이 없다."""
    mocker.patch("app.core.firebase.init_firebase")
    db = _media_doc(mocker, {"uid": "test_user_id", "type": "image", "url": "https://x/i.webp"})
    mocker.patch("app.domains.media.routes.media.get_db", return_value=db)

    res = client.post("/api/v1/media/img1/stamped")

    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "NOT_A_VIDEO"


def test_없는_미디어는_404다(mocker):
    mocker.patch("app.core.firebase.init_firebase")
    db = _media_doc(mocker, None)
    mocker.patch("app.domains.media.routes.media.get_db", return_value=db)

    res = client.post("/api/v1/media/nope/stamped")

    assert res.status_code == 404

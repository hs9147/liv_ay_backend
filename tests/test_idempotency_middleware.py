"""Idempotency-Key 미들웨어 — 재시도 한 번에 보석이 두 번 빠지지 않게.

앱은 네트워크 오류(백그라운드 전환 등)를 만나면 **같은 키로 즉시 한 번 다시 부른다.**
그 두 번째 요청이 그대로 통과하면 AI가 다시 돌고 크레딧이 다시 차감된다.

구현은 `app.core.idempotency`에 하나만 있고 **대상 경로는 배포 단위가 각자 정한다.**
그래서 여기서는 미들웨어 자체를 작은 앱에 붙여서 본다 — 어느 entrypoint의 경로
목록이 바뀌어도 이 검사는 흔들리지 않는다. 목록이 맞는지는 아래 마지막 두 검사가
따로 고정한다(그쪽이 실제로 틀리기 쉬운 자리다).
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.idempotency import install_idempotency
from app.core.idempotency import claim_request, _PROCESSING_TTL_SECONDS


@pytest.fixture
def client():
    app = FastAPI()
    install_idempotency(app, lambda path: path.startswith("/test/idempotent/"))

    @app.post("/test/idempotent/next")
    async def ok():
        return {"status": "success", "data": "dummy"}

    @app.get("/test/idempotent/next")
    async def ok_get():
        return {"status": "success", "data": "dummy_get"}

    @app.post("/test/idempotent/error")
    async def boom():
        raise HTTPException(status_code=400, detail="Error")

    @app.post("/test/other")
    async def other():
        return {"status": "success", "data": "other"}

    return TestClient(app)


@pytest.fixture
def db(mocker):
    mock_db = MagicMock()
    mocker.patch("app.core.idempotency.get_db", return_value=mock_db)
    return mock_db


@pytest.fixture
def cached(mocker):
    return mocker.patch("app.core.idempotency.get_cached_response")


@pytest.fixture
def saved(mocker):
    return mocker.patch("app.core.idempotency.save_cached_response")


@pytest.fixture(autouse=True)
def claimed(mocker):
    mock = mocker.patch("app.core.idempotency.claim_request")
    mock.return_value = {"state": "claimed"}
    return mock


def test_키가_없으면_그냥_지나간다(client, cached):
    res = client.post("/test/idempotent/next")

    assert res.status_code == 200
    assert res.json() == {"status": "success", "data": "dummy"}
    cached.assert_not_called()


def test_POST가_아니면_그냥_지나간다(client, cached):
    res = client.get("/test/idempotent/next", headers={"Idempotency-Key": "k"})

    assert res.status_code == 200
    cached.assert_not_called()


def test_대상_경로가_아니면_그냥_지나간다(client, cached):
    res = client.post("/test/other", headers={"Idempotency-Key": "k"})

    assert res.status_code == 200
    cached.assert_not_called()


def test_캐시가_있으면_그것을_돌려주고_다시_저장하지_않는다(client, db, cached, saved):
    cached.return_value = {"status_code": 201, "body": {"status": "cached"}}

    res = client.post("/test/idempotent/next", headers={"Idempotency-Key": "k"})

    assert res.status_code == 201
    assert res.json() == {"status": "cached"}
    cached.assert_called_once_with(db, "k")
    saved.assert_not_called()


def test_캐시가_없으면_돌리고_결과를_저장한다(client, db, cached, saved):
    cached.return_value = None

    res = client.post("/test/idempotent/next", headers={"Idempotency-Key": "k"})

    assert res.status_code == 200
    assert res.json() == {"status": "success", "data": "dummy"}
    # endpoint는 어느 라우트의 응답을 캐시했는지 남기려고 나중에 추가된 인자다.
    saved.assert_called_once_with(
        db, "k", 200, {"status": "success", "data": "dummy"},
        endpoint="/test/idempotent/next")


def test_진행_중_동일_요청은_완료_응답을_기다려_재사용한다(
    client, db, cached, claimed, saved, mocker,
):
    cached.side_effect = [None, {"status_code": 200, "body": {"status": "cached"}}]
    claimed.return_value = {"state": "processing"}
    mocker.patch("app.core.idempotency.asyncio.sleep", return_value=None)

    res = client.post("/test/idempotent/next", headers={"Idempotency-Key": "k"})

    assert res.status_code == 200
    assert res.json() == {"status": "cached"}
    saved.assert_not_called()


def test_실행권은_firestore_transaction으로_원자적으로_선점한다(mocker):
    db = MagicMock()
    transaction = db.transaction.return_value
    ref = db.collection.return_value.document.return_value
    snapshot = ref.get.return_value
    snapshot.exists = False
    fixed_now = datetime(2026, 9, 24, tzinfo=timezone.utc)
    mocker.patch("app.core.idempotency._now", return_value=fixed_now)
    mocker.patch(
        "app.core.idempotency.firestore.transactional",
        side_effect=lambda func: func,
    )

    result = claim_request(db, "key", "owner", "/api/v1/game/generate/video")

    assert result == {"state": "claimed"}
    ref.get.assert_called_once_with(transaction=transaction)
    claim = transaction.set.call_args.args[1]
    assert claim["state"] == "processing"
    assert claim["owner"] == "owner"
    assert (claim["expires_at"] - fixed_now).total_seconds() == _PROCESSING_TTL_SECONDS


def test_유효한_진행_중_실행권이_있으면_두번째_요청은_선점하지_않는다(mocker):
    db = MagicMock()
    transaction = db.transaction.return_value
    ref = db.collection.return_value.document.return_value
    snapshot = ref.get.return_value
    snapshot.exists = True
    fixed_now = datetime(2026, 9, 24, tzinfo=timezone.utc)
    snapshot.to_dict.return_value = {
        "state": "processing",
        "owner": "first",
        "expires_at": fixed_now.replace(year=2027),
    }
    mocker.patch("app.core.idempotency._now", return_value=fixed_now)
    mocker.patch(
        "app.core.idempotency.firestore.transactional",
        side_effect=lambda func: func,
    )

    result = claim_request(db, "key", "second")

    assert result == {"state": "processing"}
    transaction.set.assert_not_called()


def test_실패한_응답은_저장하지_않는다(client, db, cached, saved):
    """실패를 캐시하면 재시도가 영영 같은 실패를 받는다."""
    cached.return_value = None

    res = client.post("/test/idempotent/error", headers={"Idempotency-Key": "k"})

    assert res.status_code == 400
    saved.assert_not_called()


# ── 목록이 라우터를 따라갔는지 ─────────────────────────────────────

def test_생성_경로는_media_api가_지킨다():
    """라우트를 옮기면서 이 목록이 안 따라오면, 재시도 한 번에 보석이 두 번 빠진다.

    **아무 데서도 실패가 안 나는 종류다** — 요청은 둘 다 200으로 성공한다."""
    from app.entrypoints.media_api import _IDEMPOTENT_PATHS, app

    served = {r.path for r in app.routes}
    assert _IDEMPOTENT_PATHS <= served, (
        f"media-api가 지키겠다고 적어 둔 경로 중 서비스하지 않는 것: "
        f"{_IDEMPOTENT_PATHS - served}")

    # 사용자가 부르는 생성 경로는 하나도 빠지면 안 된다.
    #
    # `/internal/*`은 뺀다 — 부르는 것이 우리 서비스이고 재시도하지 않으며, 과금도
    # 여기서 하지 않는다(부른 쪽이 이미 차감했고 실패하면 그쪽이 환불한다).
    for path in served:
        if "/generate" in path and "/internal/" not in path:
            assert path in _IDEMPOTENT_PATHS, f"보호 목록에 없는 생성 경로: {path}"


def test_app_api는_자기가_서비스하는_것만_지킨다():
    """옮겨 간 경로가 목록에 남아 있으면, 있지도 않은 것을 지키는 척하게 된다."""
    from app.entrypoints.app_api import _IDEMPOTENT_PATHS, app

    served = {r.path for r in app.routes}
    assert _IDEMPOTENT_PATHS <= served

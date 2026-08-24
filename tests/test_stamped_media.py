"""표식본 파생물 캐시와 워커.

여기서 지키려는 것은 셋이다. **두 번 눌러도 한 번만 굽는가**, **죽은 실행이 잡을
영영 물고 있지 않는가**, 그리고 **한 건이 실패해도 나머지가 도는가**. 셋 다 실패해도
아무 데서도 오류가 안 나는 종류라, 검사가 없으면 조용히 틀린다.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.domains.media.services.stamped_media_service import (
    FAILED, LEASE, PENDING, READY, StampedMediaService,
)


class FakeDoc:
    def __init__(self, doc_id, data):
        self.id, self._data = doc_id, data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeDocRef:
    def __init__(self, coll, doc_id):
        self._coll, self._id = coll, doc_id

    def get(self):
        return FakeDoc(self._id, self._coll.get(self._id))

    def set(self, data):
        self._coll[self._id] = dict(data)

    def update(self, updates):
        self._coll[self._id].update(updates)


class FakeQuery:
    def __init__(self, coll, docs):
        self._coll, self._docs = coll, docs

    def limit(self, n):
        return FakeQuery(self._coll, self._docs[:n])

    def stream(self):
        return [FakeDoc(i, self._coll[i]) for i in self._docs]


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def document(self, doc_id):
        return FakeDocRef(self.docs, doc_id)

    def where(self, filter=None):
        field, value = filter.field_path, filter.value
        return FakeQuery(self.docs, [i for i, d in self.docs.items() if d.get(field) == value])


class FakeDB:
    def __init__(self):
        self.data = {"stamped_media": {}, "media_library": {}}

    def collection(self, name):
        return FakeCollection(self.data.setdefault(name, {}))


@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def svc(db):
    return StampedMediaService(db)


def test_처음_요청하면_대기로_선다(svc):
    result = svc.request("u1", "vid1")

    assert result == {"status": PENDING, "url": None}


def test_두_번_눌러도_한_번만_굽는다(svc, db):
    """키가 media_id라 중복 접수가 같은 문서다 — 멱등이 공짜로 온다."""
    svc.request("u1", "vid1")
    db.data["stamped_media"]["vid1"]["claimed_at"] = datetime.now(timezone.utc)

    svc.request("u1", "vid1")

    # 두 번째 요청이 문서를 새로 쓰면 진행 중이던 작업이 다시 대기로 돌아간다.
    assert db.data["stamped_media"]["vid1"]["claimed_at"] is not None


def test_준비된_것은_다시_굽지_않고_그대로_준다(svc, db):
    svc.request("u1", "vid1")
    svc.complete("vid1", "https://cdn/stamped/vid1.mp4")

    result = svc.request("u1", "vid1")

    assert result == {"status": READY, "url": "https://cdn/stamped/vid1.mp4"}


def test_실패한_것은_다시_시도한다(svc, db):
    """한 번 실패했다고 영영 못 받으면 안 된다."""
    svc.request("u1", "vid1")
    svc.fail("vid1", "boom")

    result = svc.request("u1", "vid1")

    assert result["status"] == PENDING


def test_집어_간_것은_다시_집히지_않는다(svc):
    svc.request("u1", "vid1")

    first = svc.claim()
    second = svc.claim()

    assert [j["media_id"] for j in first] == ["vid1"]
    assert second == []


def test_죽은_실행이_물고_있던_것은_리스가_끝나면_다시_집힌다(svc, db):
    """이게 없으면 워커가 한 번 죽을 때마다 그 영상은 영영 안 구워진다."""
    svc.request("u1", "vid1")
    svc.claim()
    db.data["stamped_media"]["vid1"]["claimed_at"] = (
        datetime.now(timezone.utc) - LEASE - timedelta(seconds=1)
    )

    again = svc.claim()

    assert [j["media_id"] for j in again] == ["vid1"]


def test_완료되면_대기_목록에서_빠진다(svc):
    svc.request("u1", "vid1")
    svc.complete("vid1", "https://cdn/x.mp4")

    assert svc.claim() == []


def test_실패도_문서에_남는다(svc, db):
    """조용히 두면 클라이언트가 영원히 준비 중을 본다."""
    svc.request("u1", "vid1")

    svc.fail("vid1", "ffmpeg exploded")

    doc = db.data["stamped_media"]["vid1"]
    assert doc["status"] == FAILED
    assert "ffmpeg" in doc["error"]
    assert doc["claimed_at"] is None


def test_실패_메시지는_잘라서_남긴다(svc, db):
    svc.request("u1", "vid1")

    svc.fail("vid1", "x" * 5000)

    assert len(db.data["stamped_media"]["vid1"]["error"]) <= 200


def test_한_건이_실패해도_나머지를_계속한다(svc, db, monkeypatch):
    """하나 때문에 실행이 죽으면 뒤의 사람들은 이유도 모르고 계속 기다린다."""
    from app.entrypoints import export_worker

    svc.request("u1", "bad")
    svc.request("u1", "good")

    async def fake_process(service, job):
        if job["media_id"] == "bad":
            raise ValueError("boom")
        service.complete(job["media_id"], "https://cdn/ok.mp4")

    monkeypatch.setattr(export_worker, "_process", fake_process)
    done = asyncio.run(export_worker.run_once(svc))

    assert done == 1
    assert db.data["stamped_media"]["good"]["status"] == READY
    assert db.data["stamped_media"]["bad"]["status"] == FAILED


def test_원본이_지워졌으면_실패로_끝낸다(svc, db):
    """구울 것이 없는데 대기로 두면 클라이언트가 영영 기다린다."""
    from app.entrypoints import export_worker

    svc.request("u1", "gone")

    asyncio.run(export_worker._process(svc, {"media_id": "gone"}))

    assert db.data["stamped_media"]["gone"]["status"] == FAILED

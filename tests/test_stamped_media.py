"""표식본 파생물 캐시.

지키려는 것은 둘이다. **한 번 구운 것을 다시 굽지 않는가**(그래야 두 번 눌러도 한 번만
돈다), 그리고 **실패했을 때 원본으로 물러서지 않는가**. 뒤엣것이 무너지면 표식 없는
파일이 성공 메시지와 함께 다운로드된다.
"""
import asyncio

import pytest

from app.domains.media.services import stamped_media_service as mod
from app.domains.media.services.stamped_media_service import (
    FAILED, READY, StampedMediaService,
)


class FakeDoc:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeDocRef:
    def __init__(self, coll, doc_id):
        self._coll, self._id = coll, doc_id

    def get(self):
        return FakeDoc(self._coll.get(self._id))

    def set(self, data):
        self._coll[self._id] = dict(data)


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def document(self, doc_id):
        return FakeDocRef(self.docs, doc_id)


class FakeDB:
    def __init__(self):
        self.data = {"stamped_media": {}}

    def collection(self, name):
        return FakeCollection(self.data.setdefault(name, {}))


class FakeBlob:
    def __init__(self):
        self.public_url = "https://cdn/stamped/vid1.mp4"
        self.uploaded = None

    def upload_from_string(self, data, content_type=""):
        self.uploaded = data

    def make_public(self):
        pass


@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def svc(db):
    return StampedMediaService(db)


@pytest.fixture
def stub(monkeypatch):
    """원본 내려받기·굽기·업로드를 갈아 끼운다 — 여기서 보려는 것은 캐시 규칙이다."""
    blob = FakeBlob()
    monkeypatch.setattr(mod, "get_bucket", lambda: type("B", (), {"blob": lambda _s, _p: blob})())

    class FakeResponse:
        content = b"original-bytes"

        def raise_for_status(self):
            pass

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return FakeResponse()

    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: FakeClient())

    async def fake_stamp(data):
        return b"stamped:" + data

    monkeypatch.setattr(mod, "stamp_video", fake_stamp)
    return blob


def test_구운_적_없으면_캐시가_비어_있다(svc):
    assert svc.cached("vid1") is None


def test_구우면_URL이_남고_다음부터는_캐시로_답한다(svc, stub):
    url = asyncio.run(svc.stamp("u1", "vid1", "https://src/v.mp4"))

    assert url == "https://cdn/stamped/vid1.mp4"
    assert svc.cached("vid1") == url
    assert stub.uploaded == b"stamped:original-bytes"


def test_실패한_기록은_캐시가_아니다(svc, db):
    """한 번 실패했다고 영영 못 받으면 안 된다 — 다시 시도할 수 있어야 한다."""
    svc._fail("u1", "vid1", "boom")

    assert svc.cached("vid1") is None
    assert db.data["stamped_media"]["vid1"]["status"] == FAILED


def test_굽다_실패하면_던지고_기록한다(svc, db, monkeypatch, stub):
    """조용히 원본 URL을 돌려주면 표식 없는 파일이 성공 메시지와 함께 나간다."""
    async def boom(_data):
        raise ValueError("ffmpeg exploded")

    monkeypatch.setattr(mod, "stamp_video", boom)

    with pytest.raises(ValueError):
        asyncio.run(svc.stamp("u1", "vid1", "https://src/v.mp4"))

    doc = db.data["stamped_media"]["vid1"]
    assert doc["status"] == FAILED
    assert "ffmpeg" in doc["error"]
    assert doc["url"] is None


def test_실패_메시지는_잘라서_남긴다(svc, db):
    svc._fail("u1", "vid1", "x" * 5000)

    assert len(db.data["stamped_media"]["vid1"]["error"]) <= 200


def test_준비된_문서에_URL이_비어_있으면_캐시로_치지_않는다(svc, db):
    """빈 URL을 그대로 넘기면 다운로드가 엉뚱한 실패로 끝나고 이유를 알 수 없다."""
    db.data["stamped_media"]["vid1"] = {"status": READY, "url": ""}

    assert svc.cached("vid1") is None


def test_인코딩은_한_번에_하나만_돈다(svc, stub, monkeypatch):
    """서비스 동시성만 믿으면 설정 한 줄이 바뀔 때 조용히 메모리가 두 배가 된다."""
    running = 0
    peak = 0

    async def watch(data):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return b"stamped"

    monkeypatch.setattr(mod, "stamp_video", watch)

    async def two():
        await asyncio.gather(
            svc.stamp("u1", "a", "https://src/a.mp4"),
            svc.stamp("u1", "b", "https://src/b.mp4"),
        )

    asyncio.run(two())

    assert peak == 1

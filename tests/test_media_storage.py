"""저장할 때 붙는 Content-Type — 웹에서만 조용히 깨지던 자리.

두 호출부가 `"webp"`를 content_type 자리에 넘기고 있었다. MIME 타입이 아니라 형식
이름이라, blob에 `Content-Type: webp`가 박혔다. 앱은 받은 바이트를 직접 디코드해서
멀쩡했고, **브라우저만 그 응답을 그림으로 못 읽었다** — 웹 미리보기가 깨지고
보관함 섬네일이 안 뜨는데, 서버 어디에서도 실패가 안 났다.

값이 틀렸다는 것을 아무도 말해 주지 않는 종류라, 던지게 만들고 여기서 고정한다.
"""
import asyncio

import pytest

from app.shared import media_storage as mod


class FakeBlob:
    def __init__(self):
        self.metadata = None
        self.content_type = None

    def upload_from_string(self, data, content_type):
        self.content_type = content_type


class FakeBucket:
    name = "livay-bucket"

    def __init__(self):
        self.blob_obj = FakeBlob()

    def blob(self, _path):
        return self.blob_obj


@pytest.fixture
def bucket(monkeypatch):
    b = FakeBucket()
    monkeypatch.setattr(
        mod.storage, "Client", lambda: type("C", (), {"bucket": lambda _s, _n: b})())
    monkeypatch.setattr(
        mod, "get_settings", lambda: type("S", (), {"gcs_bucket_name": b.name})())
    return b


def test_형식_이름만_넘기면_던진다(bucket):
    """`webp`는 MIME 타입이 아니다. 올라가고 나서야 브라우저에서 드러나면 늦다."""
    with pytest.raises(ValueError) as e:
        asyncio.run(mod.upload_bytes(b"x", "webp", "image/a.webp"))

    assert "webp" in str(e.value)
    assert bucket.blob_obj.content_type is None   # 올리지 않았다


def test_MIME_타입은_그대로_붙는다(bucket):
    asyncio.run(mod.upload_bytes(b"x", "image/webp", "image/a.webp"))

    assert bucket.blob_obj.content_type == "image/webp"


def test_기본값도_MIME_타입이다(bucket):
    asyncio.run(mod.upload_bytes(b"x"))

    assert bucket.blob_obj.content_type == "image/webp"


def test_다운로드_토큰을_심어_URL을_만든다(bucket):
    """토큰이 없으면 버킷을 공개로 열지 않는 한 앱이 그 URL로 못 받는다."""
    url = asyncio.run(mod.upload_bytes(b"x", "image/webp", "image/a b.webp"))

    token = bucket.blob_obj.metadata["firebaseStorageDownloadTokens"]
    assert url == (
        f"https://firebasestorage.googleapis.com/v0/b/{bucket.name}/o/"
        f"image%2Fa%20b.webp?alt=media&token={token}"
    )

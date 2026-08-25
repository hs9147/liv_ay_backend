"""업로드 자리 발급 — 무엇을 거절하고, 서명에 무엇을 박는가.

바이트가 서버를 지나지 않는 설계라, 여기서 볼 수 있는 것은 **자리를 내주기 전에
거르는 규칙**과 **서명이 품는 제약**뿐이다. 그 둘이 이 경계의 전부다(C7).
"""
import pytest

from app.core.errors import AppError
from app.domains.studio.services import upload_grant_service as mod
from app.domains.studio.services.upload_grant_service import (
    PAGE_MAX_BYTES,
    PAGES_MAX,
    TOTAL_MAX_BYTES,
    StudioUploadGrantService,
)

UID = "uid1"
WORK = "nd_work"


class FakeBlob:
    def __init__(self, path, signed):
        self.path = path
        self._signed = signed

    def generate_signed_url(self, **kw):
        self._signed.append({"path": self.path, **kw})
        return f"https://signed.example/{self.path}"


class FakeBucket:
    def __init__(self):
        self.signed: list[dict] = []

    def blob(self, path):
        return FakeBlob(path, self.signed)


class FakeGraph:
    def __init__(self, node=None):
        self.node = node if node is not None else {"type": "work", "node_id": WORK}

    def get_node(self, uid, node_id):
        return self.node


@pytest.fixture
def bucket(monkeypatch):
    b = FakeBucket()
    monkeypatch.setattr(mod, "_bucket", lambda: b)
    monkeypatch.setattr(mod, "_signing_identity", lambda: ("sa@example.com", "tok"))
    return b


@pytest.fixture
def svc():
    return StudioUploadGrantService(db=None, graph=FakeGraph())


def test_gives_one_slot_per_page(svc, bucket):
    out = svc.grant_comic_pages(UID, WORK, [100, 200, 300])
    assert [i["page_no"] for i in out["items"]] == [1, 2, 3]
    assert all(i["url"].startswith("https://") for i in out["items"])


def test_the_server_chooses_the_path(svc, bucket):
    # 클라이언트가 경로를 고르면 남의 자리에 쓸 수 있다.
    out = svc.grant_comic_pages(UID, WORK, [100])
    path = out["items"][0]["path"]
    assert path.startswith(f"comics/{UID}/{WORK}/")
    assert path.endswith("/p1.webp")


def test_each_publish_gets_its_own_session(svc, bucket):
    first = svc.grant_comic_pages(UID, WORK, [100])["items"][0]["path"]
    second = svc.grant_comic_pages(UID, WORK, [100])["items"][0]["path"]
    # 같은 자리를 덮으면 발행이 중간에 실패했을 때 나가 있던 웹툰이 반쯤 갈린다.
    assert first != second


def test_the_signature_pins_type_method_and_size(svc, bucket):
    svc.grant_comic_pages(UID, WORK, [4096])
    (signed,) = bucket.signed
    assert signed["method"] == "PUT"                       # 목록·삭제 권한은 주지 않는다
    assert signed["content_type"] == "image/webp"
    assert signed["headers"]["x-goog-content-length-range"] == "4096,4096"
    assert signed["version"] == "v4"


def test_the_url_expires(svc, bucket):
    out = svc.grant_comic_pages(UID, WORK, [100])
    assert 0 < out["expires_in_seconds"] <= 900


def test_it_signs_through_iam_rather_than_a_key(svc, bucket):
    """Cloud Run의 ADC는 토큰만 들고 있어 스스로 서명하지 못한다.

    이 둘을 안 넘기면 배포본이 `you need a private key to sign credentials`로
    죽는다 — 가짜 버킷은 그걸 못 잡으므로 넘기는지를 직접 본다.
    """
    svc.grant_comic_pages(UID, WORK, [100])
    (signed,) = bucket.signed
    assert signed["service_account_email"] == "sa@example.com"
    assert signed["access_token"] == "tok"


class TestRefusals:
    def test_no_pages(self, svc, bucket):
        with pytest.raises(AppError) as e:
            svc.grant_comic_pages(UID, WORK, [])
        assert e.value.code == "UNIVERSE_UPLOAD_COUNT"

    def test_too_many_pages(self, svc, bucket):
        with pytest.raises(AppError) as e:
            svc.grant_comic_pages(UID, WORK, [1] * (PAGES_MAX + 1))
        assert e.value.code == "UNIVERSE_UPLOAD_COUNT"

    def test_one_page_too_large(self, svc, bucket):
        with pytest.raises(AppError) as e:
            svc.grant_comic_pages(UID, WORK, [PAGE_MAX_BYTES + 1])
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"

    def test_empty_page(self, svc, bucket):
        # 0바이트 자리를 서명해 주면 빈 파일이 페이지 행세를 한다.
        with pytest.raises(AppError) as e:
            svc.grant_comic_pages(UID, WORK, [0])
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"

    def test_total_too_large(self, svc, bucket):
        # 장마다는 통과해도 합이 넘으면 거절한다.
        pages = [PAGE_MAX_BYTES] * (TOTAL_MAX_BYTES // PAGE_MAX_BYTES + 1)
        with pytest.raises(AppError) as e:
            svc.grant_comic_pages(UID, WORK, pages)
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"

    def test_not_a_work_node(self, bucket):
        svc = StudioUploadGrantService(db=None, graph=FakeGraph({"type": "scene"}))
        with pytest.raises(AppError) as e:
            svc.grant_comic_pages(UID, WORK, [100])
        assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"

    def test_nothing_is_signed_when_refused(self, svc, bucket):
        # 거절한 요청이 자리를 남기면 안 된다.
        with pytest.raises(AppError):
            svc.grant_comic_pages(UID, WORK, [PAGE_MAX_BYTES + 1])
        assert bucket.signed == []

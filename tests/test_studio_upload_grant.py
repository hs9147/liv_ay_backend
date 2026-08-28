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
    assert path.startswith(f"contents/{UID}/{WORK}/comics/")
    assert path.endswith("/p1.webp")


def test_upload_lands_outside_the_studio_namespace(svc, bucket):
    """발행물은 A-2 수명주기 대상이 아니다 — 그런데 웹툰은 올라온 객체를 그대로
    콘텐츠 문서가 가리킨다. studio prefix에 두면 그 규칙이 켜지는 날 함께 지워진다."""
    comic = svc.grant_comic_pages(UID, WORK, [100])["items"][0]["path"]
    reel = svc.grant_reel_video(UID, WORK, 100, "video/mp4")["item"]["path"]
    for path in (comic, reel):
        assert path.startswith("contents/")
        assert not path.startswith(("comics/", "reels/", "studio_assets/"))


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


# ── 올라온 것 확인 (C7) ────────────────────────────────────────

def webp_header(width: int) -> bytes:
    """VP8X 꼴 머리 — 폭만 정확하면 되는 시험용."""
    return (b"RIFF" + b"\0" * 4 + b"WEBP" + b"VP8X" + b"\x0a\0\0\0" + b"\0" * 4
            + (width - 1).to_bytes(3, "little") + b"\0" * 8)


class FakeStoredBlob:
    def __init__(self, size, content_type="image/webp", width=800):
        self.size = size
        self.content_type = content_type
        self.metadata = None
        self.patched = False
        self._header = webp_header(width)

    def download_as_bytes(self, start=0, end=None):
        return self._header[start:(end + 1) if end is not None else None]

    def patch(self):
        self.patched = True


class StoreBucket:
    name = "bkt"

    def __init__(self, blobs: dict):
        self._blobs = blobs

    def get_blob(self, path):
        return self._blobs.get(path)

    def blob(self, path):
        return self._blobs.get(path)


def store(monkeypatch, blobs):
    b = StoreBucket(blobs)
    monkeypatch.setattr(mod, "_bucket", lambda: b)
    return b


def paths(count, session="s1"):
    return [f"contents/{UID}/{WORK}/comics/{session}/p{i}.webp" for i in range(1, count + 1)]


class TestWebpWidth:
    def test_reads_each_webp_shape(self):
        assert mod.webp_width(webp_header(800)) == 800

    def test_refuses_to_guess(self):
        # 못 읽는 것을 0이나 기본값으로 두면 검사를 통과시킨다.
        assert mod.webp_width(b"not a webp at all............") is None

    def test_a_truncated_header_is_not_a_width(self):
        assert mod.webp_width(b"RIFF") is None


class TestVerify:
    def test_accepts_what_the_renderer_produces(self, svc, monkeypatch):
        store(monkeypatch, {p: FakeStoredBlob(1000) for p in paths(2)})
        pages = svc.verify_comic_pages(UID, WORK, "s1", 2)
        assert [p["page_no"] for p in pages] == [1, 2]
        assert all(p["width"] == 800 for p in pages)

    def test_gives_each_page_a_download_url(self, svc, monkeypatch):
        blobs = {p: FakeStoredBlob(1000) for p in paths(1)}
        store(monkeypatch, blobs)
        (page,) = svc.verify_comic_pages(UID, WORK, "s1", 1)
        # 버킷을 공개로 열지 않고 받아 가게 하는 기존 규약 — 토큰을 심고 URL을 만든다.
        assert "token=" in page["url"]
        assert next(iter(blobs.values())).patched

    def test_a_missing_page_stops_the_publish(self, svc, monkeypatch):
        store(monkeypatch, {paths(2)[0]: FakeStoredBlob(1000)})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 2)
        assert e.value.code == "UNIVERSE_UPLOAD_MISSING"

    def test_something_that_is_not_a_page(self, svc, monkeypatch):
        store(monkeypatch, {p: FakeStoredBlob(1000, content_type="application/zip")
                            for p in paths(1)})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 1)
        assert e.value.code == "UNIVERSE_UPLOAD_TYPE"

    def test_a_page_too_wide_to_be_ours(self, svc, monkeypatch):
        store(monkeypatch, {p: FakeStoredBlob(1000, width=4000) for p in paths(1)})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 1)
        assert e.value.code == "UNIVERSE_UPLOAD_DIMENSION"

    def test_a_page_too_narrow(self, svc, monkeypatch):
        store(monkeypatch, {p: FakeStoredBlob(1000, width=100) for p in paths(1)})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 1)
        assert e.value.code == "UNIVERSE_UPLOAD_DIMENSION"

    def test_the_total_is_checked_too(self, svc, monkeypatch):
        # 장마다는 통과해도 합이 넘으면 거절한다.
        many = paths(40)
        store(monkeypatch, {p: FakeStoredBlob(PAGE_MAX_BYTES) for p in many})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 40)
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"

    def test_an_empty_object_is_not_a_page(self, svc, monkeypatch):
        store(monkeypatch, {p: FakeStoredBlob(0) for p in paths(1)})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 1)
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"

    def test_no_pages_at_all(self, svc, monkeypatch):
        store(monkeypatch, {})
        with pytest.raises(AppError) as e:
            svc.verify_comic_pages(UID, WORK, "s1", 0)
        assert e.value.code == "UNIVERSE_UPLOAD_COUNT"


# ── 영상 (스키마 §4 — mp4와 webm을 함께 받는다) ─────────────────

MP4_HEAD = b"\x00\x00\x00\x20ftypisom" + b"\0" * 20
WEBM_HEAD = b"\x1a\x45\xdf\xa3" + b"\0" * 28


class FakeVideoBlob:
    def __init__(self, size, content_type="video/webm", head=WEBM_HEAD):
        self.size = size
        self.content_type = content_type
        self.metadata = None
        self.patched = False
        self._head = head

    def download_as_bytes(self, start=0, end=None):
        return self._head[start:(end + 1) if end is not None else None]

    def patch(self):
        self.patched = True


class TestContainerSniff:
    def test_a_real_mp4(self):
        assert mod.container_matches("video/mp4", MP4_HEAD)

    def test_a_real_webm(self):
        assert mod.container_matches("video/webm", WEBM_HEAD)

    def test_a_zip_wearing_an_mp4_name(self):
        # Content-Type은 올리는 쪽이 정하는 값이라 이름만 믿으면 안 된다.
        assert not mod.container_matches("video/mp4", b"PK\x03\x04" + b"\0" * 28)

    def test_a_type_we_do_not_take(self):
        assert not mod.container_matches("video/avi", b"RIFF" + b"\0" * 28)


class TestReelGrant:
    def test_gives_one_place_for_one_video(self, svc, bucket):
        out = svc.grant_reel_video(UID, WORK, 5000, "video/webm")
        assert out["item"]["path"].endswith("/v.webm")
        assert out["item"]["path"].startswith(f"contents/{UID}/{WORK}/reels/")

    def test_the_extension_follows_the_type(self, svc, bucket):
        assert svc.grant_reel_video(UID, WORK, 5000, "video/mp4")["item"]["path"].endswith("/v.mp4")

    def test_the_signature_pins_the_video_too(self, svc, bucket):
        svc.grant_reel_video(UID, WORK, 5000, "video/mp4")
        (signed,) = bucket.signed
        assert signed["content_type"] == "video/mp4"
        assert signed["headers"]["x-goog-content-length-range"] == "5000,5000"

    def test_a_type_we_cannot_play(self, svc, bucket):
        with pytest.raises(AppError) as e:
            svc.grant_reel_video(UID, WORK, 5000, "video/quicktime")
        assert e.value.code == "UNIVERSE_UPLOAD_TYPE"

    def test_a_video_too_large_to_carry(self, svc, bucket):
        with pytest.raises(AppError) as e:
            svc.grant_reel_video(UID, WORK, mod.VIDEO_MAX_BYTES + 1, "video/webm")
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"


class TestReelVerify:
    def path(self, ext="webm", session="s1"):
        return f"contents/{UID}/{WORK}/reels/{session}/v.{ext}"

    def test_accepts_what_the_browser_recorded(self, svc, monkeypatch):
        blobs = {self.path(): FakeVideoBlob(5000)}
        store(monkeypatch, blobs)
        out = svc.verify_reel_video(UID, WORK, "s1", "video/webm")
        assert out["bytes"] == 5000 and "token=" in out["url"]
        assert blobs[self.path()].patched

    def test_a_missing_video_stops_the_publish(self, svc, monkeypatch):
        store(monkeypatch, {})
        with pytest.raises(AppError) as e:
            svc.verify_reel_video(UID, WORK, "s1", "video/webm")
        assert e.value.code == "UNIVERSE_UPLOAD_MISSING"

    def test_a_file_that_is_not_what_it_claims(self, svc, monkeypatch):
        # 이름은 webm인데 속이 아니다.
        store(monkeypatch, {self.path(): FakeVideoBlob(5000, head=b"PK\x03\x04" + b"\0" * 28)})
        with pytest.raises(AppError) as e:
            svc.verify_reel_video(UID, WORK, "s1", "video/webm")
        assert e.value.code == "UNIVERSE_UPLOAD_TYPE"

    def test_the_stored_type_must_agree(self, svc, monkeypatch):
        store(monkeypatch, {self.path(): FakeVideoBlob(5000, content_type="video/mp4")})
        with pytest.raises(AppError) as e:
            svc.verify_reel_video(UID, WORK, "s1", "video/webm")
        assert e.value.code == "UNIVERSE_UPLOAD_TYPE"

    def test_an_empty_object_is_not_a_video(self, svc, monkeypatch):
        store(monkeypatch, {self.path(): FakeVideoBlob(0)})
        with pytest.raises(AppError) as e:
            svc.verify_reel_video(UID, WORK, "s1", "video/webm")
        assert e.value.code == "UNIVERSE_UPLOAD_TOO_LARGE"


class TestSweep:
    """청소 — 낸 것만 남기고 나머지를 지운다 (스키마 U-1·U-3)."""

    def _client(self, monkeypatch, names):
        deleted = []

        class B:
            def __init__(self, name):
                self.name = name

            def delete(self):
                deleted.append(self.name)

        class C:
            def list_blobs(self, _bucket, prefix=None):
                return [B(n) for n in names if n.startswith(prefix or "")]

        monkeypatch.setattr(mod, "_bucket", lambda: object())
        monkeypatch.setattr(mod.storage, "Client", lambda *a, **k: C())
        return deleted

    def test_keeps_what_was_just_published(self, svc, monkeypatch):
        names = [f"contents/{UID}/{WORK}/comics/keep/p1.webp",
                 f"contents/{UID}/{WORK}/comics/old/p1.webp"]
        deleted = self._client(monkeypatch, names)
        assert svc.sweep_other_sessions(UID, "comics", WORK, "keep") == 1
        assert deleted == [f"contents/{UID}/{WORK}/comics/old/p1.webp"]

    def test_sweeps_an_abandoned_attempt_too(self, svc, monkeypatch):
        # 굽다 그만둔 자리는 서버가 그때는 못 지운다 — 다음 발행이 데려간다.
        names = [f"contents/{UID}/{WORK}/comics/keep/p1.webp",
                 f"contents/{UID}/{WORK}/comics/gaveup/p1.webp",
                 f"contents/{UID}/{WORK}/comics/gaveup/p2.webp"]
        deleted = self._client(monkeypatch, names)
        assert svc.sweep_other_sessions(UID, "comics", WORK, "keep") == 2
        assert all("gaveup" in n for n in deleted)

    def test_does_not_reach_another_work(self, svc, monkeypatch):
        names = [f"contents/{UID}/{WORK}/comics/keep/p1.webp",
                 f"contents/{UID}/nd_other/comics/sess/p1.webp"]
        deleted = self._client(monkeypatch, names)
        svc.sweep_other_sessions(UID, "comics", WORK, "keep")
        assert deleted == []

    def test_does_not_reach_another_author(self, svc, monkeypatch):
        names = [f"contents/{UID}/{WORK}/comics/keep/p1.webp",
                 f"contents/someone_else/{WORK}/comics/sess/p1.webp"]
        deleted = self._client(monkeypatch, names)
        svc.sweep_other_sessions(UID, "comics", WORK, "keep")
        assert deleted == []

    def test_comics_and_reels_do_not_sweep_each_other(self, svc, monkeypatch):
        names = [f"contents/{UID}/{WORK}/comics/keep/p1.webp",
                 f"contents/{UID}/{WORK}/reels/sess/v.webm"]
        deleted = self._client(monkeypatch, names)
        svc.sweep_other_sessions(UID, "comics", WORK, "keep")
        assert deleted == []

    def test_a_broken_store_does_not_undo_the_publish(self, svc, monkeypatch):
        """청소가 안 됐다고 이미 성공한 발행을 되돌리면 작가는 낸 것이 안 났다고 듣는다."""
        monkeypatch.setattr(mod, "_bucket", lambda: object())

        class Broken:
            def list_blobs(self, *a, **k):
                raise RuntimeError("storage down")

        monkeypatch.setattr(mod.storage, "Client", lambda *a, **k: Broken())
        assert svc.sweep_other_sessions(UID, "comics", WORK, "keep") == 0

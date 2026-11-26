"""일괄 짓기 — 원문만 있거나 실패한 것만 짓고, 하나가 깨져도 나머지는 짓는다."""
import asyncio

from app.domains.canon.service import build_pending
from tests.canon.test_canon import TEXT
from tests.canon.test_contents import make


class _Snap:
    def __init__(self, id_, data):
        self.id, self._d = id_, data

    def to_dict(self):
        return dict(self._d)


def _with_stream(db):
    orig = db.collection

    def collection(coll):
        c = orig(coll)
        c.stream = lambda: [_Snap(k[1], v) for k, v in list(db.data.items()) if k[0] == coll]
        return c
    db.collection = collection


def test_builds_pending_and_failed_skips_the_rest_and_survives_a_broken_source():
    svc, db, uploads = make()
    _with_stream(db)
    for cid, status in [("a", "source_only"), ("b", "failed"), ("c", "ready"), ("d", "building"), ("e", "source_only")]:
        uploads[cid] = TEXT
        db.data[("contents_private", cid)] = {"canon": {"status": status, "source_url": f"gs://b/canon/{cid}/source.txt"}}
    db.data[("contents_private", "f")] = {"title": "원문 없음"}
    uploads.pop("e")                                  # 원문 파일이 사라진 콘텐츠

    report = asyncio.run(build_pending(svc))

    by = {r["content_id"]: r["status"] for r in report}
    assert by == {"a": "ready", "b": "ready", "e": "failed"}
    assert db.data[("contents_private", "a")]["canon"]["status"] == "ready"
    assert db.data[("contents_private", "c")]["canon"]["status"] == "ready"
    assert db.data[("contents_private", "d")]["canon"]["status"] == "building"


def test_only_limits_the_batch():
    svc, db, uploads = make()
    _with_stream(db)
    for cid in ("a", "b"):
        uploads[cid] = TEXT
        db.data[("contents_private", cid)] = {"canon": {"status": "source_only", "source_url": f"gs://b/canon/{cid}/source.txt"}}
    assert [r["content_id"] for r in asyncio.run(build_pending(svc, only=["b"]))] == ["b"]


def test_adult_work_is_built_with_the_safety_filter_relaxed():
    """성인 작품을 기본 필터로 지으면 회 추출이 통째로 거절된다(운영 실측 5편)."""
    from app.domains.canon.build import CanonBuilder, default_llm
    from app.domains.canon.store import MemoryCanonStore
    assert CanonBuilder(MemoryCanonStore(), is_adult=True).llm.keywords == {"is_adult": True}
    assert CanonBuilder(MemoryCanonStore()).llm is default_llm

    svc, db, uploads = make()
    seen = []
    inner = svc.builder
    svc.builder = lambda store, is_adult=False: seen.append(is_adult) or inner(store, is_adult=is_adult)
    uploads["a"] = TEXT
    db.data[("contents_public", "a")] = {"is_adult": True}
    db.data[("contents_private", "a")] = {"canon": {"status": "source_only", "source_url": "gs://b/canon/a/source.txt"}}
    _with_stream(db)
    asyncio.run(build_pending(svc))
    assert seen == [True]

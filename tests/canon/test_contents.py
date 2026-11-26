import asyncio

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.build import CanonBuilder
from app.domains.canon.service import CanonContents
from app.domains.canon.store import MemoryCanonStore
from tests.canon.test_canon import TEXT, FakeLlm, fake_embed


class Doc:
    def __init__(self, data):
        self._d = data

    @property
    def exists(self):
        return self._d is not None

    def to_dict(self):
        return None if self._d is None else dict(self._d)


class Ref:
    def __init__(self, db, coll, id_):
        self.db, self.key = db, (coll, id_)

    def get(self):
        return Doc(self.db.data.get(self.key))

    def set(self, data, merge=False):
        cur = self.db.data.get(self.key) if merge else None
        if cur is None:
            self.db.data[self.key] = dict(data)
            return
        for k, v in data.items():
            if isinstance(v, dict) and isinstance(cur.get(k), dict):
                cur[k] = {**cur[k], **v}
            else:
                cur[k] = v


class FakeDb:
    def __init__(self):
        self.data = {}

    def collection(self, coll):
        db = self

        class C:
            def document(self, id_):
                return Ref(db, coll, id_)
        return C()


def fake_builder(store, is_adult=False):
    return CanonBuilder(store, FakeLlm(), fake_embed, is_adult=is_adult)


def make():
    db, store, uploads = FakeDb(), MemoryCanonStore(), {}

    def upload(cid, text):
        uploads[cid] = text
        return f"gs://b/canon/{cid}/source.txt"
    return CanonContents(db, store, upload=upload, download=lambda url: uploads[url.split("/")[-2]],
                         builder=fake_builder), db, uploads


def test_create_build_status_and_never_writes_legacy_fields():
    svc, db, uploads = make()
    cid = svc.create("u1", "작가", "삼국지", "도원결의부터", False, TEXT)
    assert uploads[cid] == TEXT.strip()
    priv = db.data[("contents_private", cid)]
    assert priv["canon"]["status"] == "building"
    assert not {"characters", "events", "scenes", "initial_relations", "context_storage_url"} & set(priv)
    asyncio.run(svc.build(cid, TEXT))
    st = svc.status("u1", cid)
    assert st["status"] == "ready" and st["chapters"] == 3 and st["characters"] == 7 and st["start_chapter"] == 1


def test_build_failure_marks_failed():
    svc, db, _ = make()
    cid = svc.create("u1", "", "t", "", False, TEXT)

    class Boom:
        def __init__(self, store, is_adult=False):
            pass

        async def build(self, *a, **k):
            raise RuntimeError("x")
    svc.builder = Boom
    with pytest.raises(RuntimeError):
        asyncio.run(svc.build(cid, TEXT))
    assert db.data[("contents_private", cid)]["canon"]["status"] == "failed"


def test_rebuild_reads_uploaded_source_and_requires_owner():
    svc, db, _ = make()
    cid = svc.create("u1", "", "t", "", False, TEXT)
    with pytest.raises(AppPermissionError):
        svc.prepare_rebuild("u2", cid)
    assert svc.prepare_rebuild("u1", cid) == TEXT.strip()
    db.data[("contents_private", cid)]["canon"]["source_url"] = ""
    with pytest.raises(AppError) as e:
        svc.prepare_rebuild("u1", cid)
    assert e.value.code == "SOURCE_MISSING"


def test_characters_visibility_search_and_card_edit():
    svc, db, _ = make()
    cid = svc.create("u1", "", "t", "", False, TEXT)
    asyncio.run(svc.build(cid, TEXT))
    with pytest.raises(AppPermissionError):
        asyncio.run(svc.characters("u2", cid))           # 비공개는 주인만
    db.data[("contents_public", cid)]["is_published"] = True
    page = asyncio.run(svc.characters("u2", cid, q="운장"))
    assert page["total"] == 1 and page["characters"][0]["name"] == "관우"
    top = asyncio.run(svc.characters("u1", cid, limit=2))["characters"]
    assert top[0]["appearances"] >= top[1]["appearances"]
    guan = page["characters"][0]["character_id"]
    with pytest.raises(AppPermissionError):
        asyncio.run(svc.update_card("u2", cid, guan, {"description": "x"}))
    asyncio.run(svc.update_card("u1", cid, guan, {"description": "미염공", "first_chapter": 99}))
    edited = asyncio.run(svc.characters("u1", cid, q="관우"))["characters"][0]
    assert edited["description"] == "미염공" and edited["first_chapter"] == 1   # 소개·소속만 고칠 수 있다
    with pytest.raises(AppError):
        asyncio.run(svc.update_card("u1", cid, "nobody", {"faction": "x"}))


def test_settings_start_chapter_range_and_republish_rule():
    svc, db, _ = make()
    cid = svc.create("u1", "", "t", "", False, TEXT)
    asyncio.run(svc.build(cid, TEXT))
    svc.update_settings("u1", cid, start_chapter=3)
    assert svc.status("u1", cid)["start_chapter"] == 3
    with pytest.raises(AppError):
        svc.update_settings("u1", cid, start_chapter=4)
    db.data[("contents_public", cid)].update(is_published=True, status="published")
    svc.update_settings("u1", cid, title="새 제목")
    pub = db.data[("contents_public", cid)]
    assert pub["title"] == "새 제목" and pub["is_published"] is False and pub["status"] == "saved"


def test_create_rejects_empty_source():
    svc, _, _ = make()
    with pytest.raises(AppError):
        svc.create("u1", "", "t", "", False, "   ")


def test_routes(mocker):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.core.dependencies import AuthenticatedUser, get_current_user
    from app.domains.canon import routes

    svc, db, _ = make()
    mocker.patch.object(routes, "get_contents", return_value=svc)

    async def ok(*a, **k):
        return None
    mocker.patch.object(routes, "moderate", ok)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(uid="u1", email=None)
    c = TestClient(app)
    r = c.post("/api/v1/canon/contents", json={"title": "삼국지", "text": TEXT})
    assert r.status_code == 201
    cid = r.json()["content_id"]
    assert c.get(f"/api/v1/canon/contents/{cid}").json()["status"] in ("building", "ready")
    assert c.get("/api/v1/canon/contents/none").status_code == 404
    assert c.patch(f"/api/v1/canon/contents/{cid}/settings", json={"start_chapter": 0}).status_code == 422

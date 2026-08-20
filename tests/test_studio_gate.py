"""Studio 접근 게이트 (A-1) — 누가 들어오고 누가 막히는가.

라우트 테스트는 이 게이트를 override해서 지나간다. 그래서 판정 자체는 여기서만 본다.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.core.dependencies import AuthenticatedUser
from app.domains.studio import deps


def _user(plan=None, grade=None, expires_at=None):
    doc = {}
    if plan is not None:
        doc["subscription"] = {"plan": plan, "expires_at": expires_at}
    if grade is not None:
        doc["creator_grade"] = {"grade": grade}
    return doc


class TestIsProPlan:
    """접근 자격 — Pro 구독이거나 pro_creator 등급이면 된다."""

    def test_pro_subscription_passes(self):
        assert deps._is_pro_plan(_user(plan="pro"))

    def test_pro_creator_passes_without_any_subscription(self):
        assert deps._is_pro_plan(_user(grade="pro_creator"))

    def test_pro_creator_passes_while_on_a_free_plan(self):
        assert deps._is_pro_plan(_user(plan="free", grade="pro_creator"))

    def test_free_player_is_refused(self):
        assert not deps._is_pro_plan(_user(plan="free", grade="player"))

    def test_empty_document_is_refused(self):
        assert not deps._is_pro_plan({})

    def test_legacy_string_grade_does_not_crash(self):
        # 과거 문서가 creator_grade를 문자열로 들고 있어도 500이 아니라 거절이다.
        assert not deps._is_pro_plan({"creator_grade": "pro_creator"})


class TestGates:
    @pytest.fixture(autouse=True)
    def _db(self, monkeypatch):
        self.doc = {}
        outer = self

        class Doc:
            exists = True

            def to_dict(self):
                return outer.doc

        class Coll:
            def document(self, _uid):
                return self

            def get(self):
                return Doc()

        monkeypatch.setattr(deps, "get_db", lambda: type("DB", (), {"collection": lambda s, n: Coll()})())

    @property
    def _who(self):
        return AuthenticatedUser(uid="u1", email="a@b.c")

    @pytest.mark.asyncio
    async def test_pro_creator_may_read(self):
        self.doc = _user(grade="pro_creator")
        assert await deps.require_studio_read(self._who) is not None

    @pytest.mark.asyncio
    async def test_pro_creator_may_write(self):
        # 구독이 없으니 만료도 없다 — 등급만으로 쓰기까지 간다.
        self.doc = _user(grade="pro_creator")
        assert await deps.require_pro(self._who) is not None

    @pytest.mark.asyncio
    async def test_free_player_is_refused_with_pro_required(self):
        self.doc = _user(plan="free", grade="player")
        with pytest.raises(HTTPException) as e:
            await deps.require_studio_read(self._who)
        assert e.value.detail["code"] == "STUDIO_PRO_REQUIRED"

    @pytest.mark.asyncio
    async def test_expired_pro_may_read_but_not_write(self):
        past = datetime.now(timezone.utc) - timedelta(days=1)
        self.doc = _user(plan="pro", expires_at=past)
        assert await deps.require_studio_read(self._who) is not None
        with pytest.raises(HTTPException) as e:
            await deps.require_pro(self._who)
        assert e.value.detail["code"] == "STUDIO_SUBSCRIPTION_EXPIRED"

"""CommentService — **작가가 켠 표면에서만.**

이 기능의 위험은 "덧글이 안 달린다"가 아니라 **열지 않은 사람에게 열리는 것**이다.
그래서 검사의 절반이 기본값과 거절에 있다.
"""
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.content.services.comment_service import (
    MAX_COMMENT_LENGTH,
    CommentService,
)
from tests.test_community_service import FakeDb, _register

AUTHOR = "author1"
READER = "reader1"
STRANGER = "stranger1"


@pytest.fixture
def db():
    fake = FakeDb()
    fake.collections.setdefault("users", {})[READER] = {"nickname": "읽는사람"}
    fake.collections["users"][AUTHOR] = {"nickname": "달빛작가"}
    return fake


@pytest.fixture
def svc(db):
    return CommentService(db)


def _allow(svc, author_page=True, work_pages=True, uid=AUTHOR):
    return svc.set_settings(uid, author_page, work_pages)


# ── 기본값: 닫혀 있다 ────────────────────────────────────────

def test_comments_are_off_until_the_author_turns_them_on(svc, db):
    _register(db, "c1", AUTHOR)

    assert svc.settings_of(AUTHOR) == {"author_page": False, "work_pages": False}
    assert svc.list_comments("author", AUTHOR) == {"enabled": False, "comments": []}
    assert svc.list_comments("work", "c1") == {"enabled": False, "comments": []}


def test_writing_to_a_closed_surface_is_refused(svc, db):
    # 화면이 입력칸을 그렸더라도 서버가 막는다.
    _register(db, "c1", AUTHOR)
    for target_type, target_id in (("author", AUTHOR), ("work", "c1")):
        with pytest.raises(AppError) as e:
            svc.add_comment(READER, target_type, target_id, "안녕하세요")
        assert e.value.code == "COMMENTS_DISABLED"


def test_a_closed_surface_says_so_instead_of_looking_empty(svc, db):
    """꺼진 것과 아무도 안 쓴 것은 다르다.

    빈 목록으로 답하면 앱은 "아직 아무도 안 썼다"로 그리고, 작가가 닫아 둔 사실이
    화면에서 사라진다.
    """
    _allow(svc)
    svc.add_comment(READER, "author", AUTHOR, "잘 봤습니다")
    svc.set_settings(AUTHOR, author_page=False, work_pages=True)

    listing = svc.list_comments("author", AUTHOR)
    assert listing["enabled"] is False
    assert listing["comments"] == []


def test_each_surface_is_turned_on_separately(svc, db):
    # "작가 페이지는 열되 작품은 닫는다"가 실제로 있는 선택이다.
    _register(db, "c1", AUTHOR)
    _allow(svc, author_page=True, work_pages=False)

    svc.add_comment(READER, "author", AUTHOR, "응원합니다")
    with pytest.raises(AppError) as e:
        svc.add_comment(READER, "work", "c1", "재밌어요")
    assert e.value.code == "COMMENTS_DISABLED"


def test_work_comments_follow_the_works_author_not_the_writer(svc, db):
    # 읽는 사람이 자기 설정을 켜도 남의 작품이 열리지는 않는다.
    _register(db, "c1", AUTHOR)
    svc.set_settings(READER, author_page=True, work_pages=True)

    with pytest.raises(AppError) as e:
        svc.add_comment(READER, "work", "c1", "재밌어요")
    assert e.value.code == "COMMENTS_DISABLED"


# ── 쓰기 ─────────────────────────────────────────────────────

def test_a_comment_keeps_who_wrote_it(svc, db):
    _allow(svc)
    out = svc.add_comment(READER, "author", AUTHOR, "  잘 봤습니다  ")

    assert out["body"] == "잘 봤습니다"          # 앞뒤 공백은 내용이 아니다
    assert out["author_uid"] == READER
    assert out["author_nickname"] == "읽는사람"
    assert out["comment_id"].startswith("cm_")
    # 표면 주인은 내보내지 않는다 — 화면이 쓸 일이 없다.
    assert "owner_uid" not in out


def test_empty_and_oversized_comments_are_refused(svc):
    _allow(svc)
    with pytest.raises(AppError) as empty:
        svc.add_comment(READER, "author", AUTHOR, "   ")
    assert empty.value.code == "COMMENT_EMPTY"

    with pytest.raises(AppError) as long:
        svc.add_comment(READER, "author", AUTHOR, "가" * (MAX_COMMENT_LENGTH + 1))
    assert long.value.code == "COMMENT_TOO_LONG"


def test_newest_first(svc, monkeypatch):
    # 시각을 직접 밀어 준다. 같은 마이크로초에 셋이 들어가면 정렬이 안정정렬로 떨어져
    # 검사가 가끔 통과하는데, 가끔 통과하는 검사는 없는 것보다 나쁘다.
    import app.domains.content.services.comment_service as mod
    times = iter([datetime(2026, 8, 20, 0, 0, s, tzinfo=timezone.utc) for s in (1, 2, 3)])
    monkeypatch.setattr(mod, "_now", lambda: next(times))

    _allow(svc)
    for body in ("첫 번째", "두 번째", "세 번째"):
        svc.add_comment(READER, "author", AUTHOR, body)

    bodies = [c["body"] for c in svc.list_comments("author", AUTHOR)["comments"]]
    assert bodies == ["세 번째", "두 번째", "첫 번째"]


def test_comments_do_not_leak_across_surfaces(svc, db):
    _register(db, "c1", AUTHOR)
    _allow(svc)
    svc.add_comment(READER, "author", AUTHOR, "작가 페이지에 씀")
    svc.add_comment(READER, "work", "c1", "작품에 씀")

    assert [c["body"] for c in svc.list_comments("author", AUTHOR)["comments"]] == ["작가 페이지에 씀"]
    assert [c["body"] for c in svc.list_comments("work", "c1")["comments"]] == ["작품에 씀"]


def test_an_unknown_target_type_is_refused(svc):
    with pytest.raises(AppError) as e:
        svc.add_comment(READER, "boardgame", "g1", "여긴 아직 아니다")
    assert e.value.code == "COMMENT_TARGET_INVALID"


# ── 열람할 수 없는 작품 ──────────────────────────────────────

def test_a_work_nobody_can_read_has_no_comments(svc, db):
    """페이지가 404인데 덧글만 열려 있으면 그 404는 비공개가 아니다.

    미등록·삭제·성인 — 열람 판정을 그대로 쓴다. 여기서 판정을 다시 쓰면 두 규칙이 된다.
    """
    _allow(svc)
    for cid, overrides in (("c_unreg", {"is_registered": False}),
                           ("c_del", {"is_deleted": True}),
                           ("c_adult", {"is_adult": True})):
        _register(db, cid, AUTHOR, **overrides)
        with pytest.raises(AppError) as listing:
            svc.list_comments("work", cid)
        assert listing.value.code == "CONTENT_NOT_FOUND"
        with pytest.raises(AppError) as write:
            svc.add_comment(READER, "work", cid, "여기 있나요?")
        assert write.value.code == "CONTENT_NOT_FOUND"


# ── 지우기 ───────────────────────────────────────────────────

def test_the_writer_can_delete_their_own(svc):
    _allow(svc)
    comment = svc.add_comment(READER, "author", AUTHOR, "지울 것")

    svc.delete_comment(READER, comment["comment_id"])
    assert svc.list_comments("author", AUTHOR)["comments"] == []


def test_the_surface_owner_can_delete_anything_on_it(svc, db):
    # 켜 놓고 지울 수 없으면 그건 덧글을 켠 것이 아니라 페이지를 내준 것이다.
    _register(db, "c1", AUTHOR)
    _allow(svc)
    on_author = svc.add_comment(READER, "author", AUTHOR, "작가 페이지 악플")
    on_work = svc.add_comment(READER, "work", "c1", "작품 악플")

    svc.delete_comment(AUTHOR, on_author["comment_id"])
    svc.delete_comment(AUTHOR, on_work["comment_id"])
    assert svc.list_comments("author", AUTHOR)["comments"] == []
    assert svc.list_comments("work", "c1")["comments"] == []


def test_a_stranger_cannot_delete(svc):
    _allow(svc)
    comment = svc.add_comment(READER, "author", AUTHOR, "남의 덧글")
    with pytest.raises(AppPermissionError):
        svc.delete_comment(STRANGER, comment["comment_id"])
    assert len(svc.list_comments("author", AUTHOR)["comments"]) == 1


def test_deleting_keeps_the_record(svc, db):
    # 신고·분쟁 때 "무엇이 지워졌는가"를 답할 수 없으면 모더레이션 창구가 성립하지 않는다.
    _allow(svc)
    comment = svc.add_comment(READER, "author", AUTHOR, "문제가 된 말")
    svc.delete_comment(AUTHOR, comment["comment_id"])

    stored = db.collections["community_comments"][comment["comment_id"]]
    assert stored["is_deleted"] is True
    assert stored["deleted_by"] == AUTHOR
    assert stored["body"] == "문제가 된 말"


def test_deleting_twice_is_not_found(svc):
    _allow(svc)
    comment = svc.add_comment(READER, "author", AUTHOR, "한 번만")
    svc.delete_comment(READER, comment["comment_id"])
    with pytest.raises(AppError) as e:
        svc.delete_comment(READER, comment["comment_id"])
    assert e.value.code == "COMMENT_NOT_FOUND"


# ── 설정 ─────────────────────────────────────────────────────

def test_settings_survive_and_can_be_turned_back_off(svc, db):
    _allow(svc)
    assert svc.settings_of(AUTHOR) == {"author_page": True, "work_pages": True}

    svc.set_settings(AUTHOR, author_page=False, work_pages=False)
    assert svc.settings_of(AUTHOR) == {"author_page": False, "work_pages": False}
    # 설정을 쓴다고 사용자 문서의 다른 것이 날아가면 안 된다.
    assert db.collections["users"][AUTHOR]["nickname"] == "달빛작가"


def test_settings_of_a_user_we_have_never_seen(svc):
    assert svc.settings_of("nobody") == {"author_page": False, "work_pages": False}

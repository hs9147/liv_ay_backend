"""CommunityService — 열람 표면이 무엇을 내보내고 무엇을 내보내지 않는가.

이 서비스의 위험은 "안 보인다"가 아니라 "보이면 안 되는 것이 보인다"쪽이다. 그래서
검사도 대부분 부정형이다 — 게임 페이로드, 비공개 작품, 성인 콘텐츠.
"""
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError
from app.domains.content.services.community_service import CommunityService


class FakeSnapshot:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data else None


class FakeDocRef:
    def __init__(self, coll, doc_id):
        self._coll, self._id = coll, doc_id

    def get(self):
        return FakeSnapshot(self._coll.get(self._id))

    # 쓰기는 덧글이 생기면서 필요해졌다 (열람 서비스는 읽기만 한다).
    def set(self, data, merge=False):
        if merge and self._id in self._coll:
            self._coll[self._id].update(dict(data))
        else:
            self._coll[self._id] = dict(data)

    def update(self, updates):
        self._coll[self._id].update(updates)


class FakeQuery:
    def __init__(self, docs):
        self._docs = docs

    def stream(self):
        return [FakeSnapshot(d) for d in self._docs]


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def document(self, doc_id):
        return FakeDocRef(self.docs, doc_id)

    def where(self, filter):
        return FakeQuery([d for d in self.docs.values()
                          if d.get(filter.field_path) == filter.value])


class FakeDb:
    def __init__(self):
        self.collections: dict[str, dict] = {}

    def collection(self, name):
        return FakeCollection(self.collections.setdefault(name, {}))


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def svc(db):
    return CommunityService(db)


def _register(db, content_id="c1", author="author1", **overrides):
    """작품등록 직후의 public 문서. **등록이 목록에 올라가는 단계다.**

    퍼블리시(`is_published`)는 creator 등급과 평가 점수를 더 요구하는 상위 단계라
    featured·trending에만 걸린다. 그래서 기본값이 `is_registered=True,
    is_published=False`이고, 이 상태가 열람되는 것이 맞다.
    """
    doc = {
        "content_id": content_id,
        "author_uid": author,
        "author_nickname": "달빛작가",
        "title": "달빛 아래",
        "synopsis": "어느 밤의 이야기",
        "thumbnail_url": "https://x/t.png",
        "era": "현대",
        "background_description": "골목",
        "avg_rating": 4.2,
        "rating_count": 11,
        "play_count": 340,
        "is_registered": True,
        "is_published": False,
        "is_deleted": False,
        "is_adult": False,
        "created_at": datetime(2026, 8, 1, tzinfo=timezone.utc).isoformat(),
        # 게임 페이로드 — 열람 응답에 절대 나오면 안 되는 것들. 실제로는 private 문서에
        # 있지만, public 문서에 섞여 있어도 투영이 걸러야 한다.
        "context": "비밀 설정문",
        "characters": [{"name": "리나"}],
        "events": [{"id": "e1"}],
        "max_players": 4,
        "game_mode": "sync",
        **overrides,
    }
    db.collections.setdefault("contents_public", {})[content_id] = doc
    return content_id


# ── 나오는 것 ────────────────────────────────────────────────

def test_work_page_shows_what_a_reader_needs(svc, db):
    _register(db)
    page = svc.work_page("c1")

    assert page["title"] == "달빛 아래"
    assert page["synopsis"] == "어느 밤의 이야기"
    assert page["thumbnail_url"] == "https://x/t.png"
    assert page["author_nickname"] == "달빛작가"
    assert page["avg_rating"] == 4.2
    assert page["era"] == "현대"


def test_author_page_lists_their_registered_works(svc, db):
    _register(db, "c1", "author1")
    _register(db, "c2", "author1")
    _register(db, "c3", "author2")

    page = svc.author_page("author1")
    assert page["work_count"] == 2
    assert {w["content_id"] for w in page["works"]} == {"c1", "c2"}
    assert page["nickname"] == "달빛작가"


def test_author_with_nothing_registered_is_an_empty_page_not_an_error(svc, db):
    # 발행을 내린 작가와 없는 작가는 구분할 수 없다. 빈 페이지가 맞는 답이다.
    _register(db, "c1", "author1", is_registered=False)
    page = svc.author_page("author1")
    assert page["work_count"] == 0
    assert page["works"] == []


def test_registered_but_unpublished_work_is_browsable(svc, db):
    """등록만 하고 퍼블리시 전인 작품도 community에서 보인다.

    여기가 처음에 틀렸던 자리다. `is_published`로 걸면 community가 앱 목록
    (`content_service.get_content_list` — `is_registered`로 거른다)보다 **좁은**
    답을 내놓는다. 더 안전한 것이 아니라 다른 답이고, 한 스키마에 답이 둘인 것이
    결정 32가 막는 상태다.
    """
    _register(db, "c1", is_published=False)
    assert svc.work_page("c1")["content_id"] == "c1"
    assert svc.author_page("author1")["work_count"] == 1


# ── 나오면 안 되는 것 ────────────────────────────────────────

def test_the_game_payload_does_not_come_out(svc, db):
    # ContentDetail은 "게임 시작용 상세 응답"이다. 열람 화면에 그걸 실으면 설정문과
    # 등장인물·사건이 통째로 독자에게 나간다 (결정 32).
    _register(db)
    page = svc.work_page("c1")

    for leaked in ("context", "characters", "events", "max_players", "game_mode"):
        assert leaked not in page, leaked


def test_unregistered_work_reads_as_absent(svc, db):
    # 존재를 확인시켜 주는 응답은 비공개가 아니다 — 보드게임 패키지와 같은 판단.
    _register(db, "c1", is_registered=False)
    with pytest.raises(AppError) as e:
        svc.work_page("c1")
    assert e.value.code == "CONTENT_NOT_FOUND"


def test_deleted_work_reads_as_absent(svc, db):
    _register(db, "c1", is_deleted=True)
    with pytest.raises(AppError):
        svc.work_page("c1")


def test_adult_content_stays_out_of_community(svc, db):
    # 앱에 이미 성인 인증 경로가 있다. 그 판정을 여기서 다시 구현하면 같은 규칙의
    # 두 번째 사본이 생긴다 — 실으려면 그 경로를 연결해야 한다.
    _register(db, "c1", is_adult=True)
    _register(db, "c2", is_adult=False)

    with pytest.raises(AppError):
        svc.work_page("c1")
    assert [w["content_id"] for w in svc.author_page("author1")["works"]] == ["c2"]


def test_missing_work(svc):
    with pytest.raises(AppError) as e:
        svc.work_page("nope")
    assert e.value.code == "CONTENT_NOT_FOUND"


def test_origin_is_passed_through_for_the_source_label(svc, db):
    # 결정 22 — 공식/2차 창작 출처를 community에 명시한다. 지금은 발행 경로가 채우지
    # 않아 대개 None이고, 그건 "원작자 공식"이 기본이라는 뜻이다.
    _register(db, "c1")
    assert svc.work_page("c1")["origin"] is None

    _register(db, "c2", origin={"kind": "fan", "source_content_id": "c1"})
    assert svc.work_page("c2")["origin"]["kind"] == "fan"


# ── 커뮤니티 탭 랜딩 (작가 지정 없는 목록) ────────────────────

def test_browse_lists_public_works_across_authors(svc, db):
    _register(db, "c1", "author1")
    _register(db, "c2", "author2")

    works = svc.browse()
    assert {w["content_id"] for w in works} == {"c1", "c2"}


def test_browse_uses_the_same_visibility_rule_as_the_author_page(svc, db):
    # 다시 쓰면 규칙이 두 벌 된다 — author_page가 거르는 것을 여기서도 거른다.
    _register(db, "c_ok", "author1")
    _register(db, "c_unreg", "author1", is_registered=False)
    _register(db, "c_del", "author1", is_deleted=True)
    _register(db, "c_adult", "author1", is_adult=True)

    assert [w["content_id"] for w in svc.browse()] == ["c_ok"]


def test_browse_is_newest_first(svc, db):
    _register(db, "c_old", "a", created_at="2026-08-01T00:00:00+00:00")
    _register(db, "c_new", "a", created_at="2026-08-20T00:00:00+00:00")

    assert [w["content_id"] for w in svc.browse()] == ["c_new", "c_old"]


def test_browse_respects_the_limit(svc, db):
    for i in range(3):
        _register(db, f"c{i}", "a")

    assert len(svc.browse(limit=2)) == 2


def test_browse_when_nothing_is_public_yet(svc):
    assert svc.browse() == []


def test_the_projection_carries_the_ai_disclosure_basis(svc, db):
    # 표시할 근거가 열람 투영에 안 실리면 화면은 붙일 데이터가 없다.
    _register(db, "c1", "author1", ai_provenance={"images": True, "text_ai_assisted": False})
    page = svc.work_page("c1")
    assert page["ai_provenance"] == {"images": True, "text_ai_assisted": False}


def test_content_without_the_field_answers_with_an_empty_map(svc, db):
    # 운영 전 데이터(소급 안 함) — 없는 것을 없다고 답한다. 화면은 라벨을 안 붙인다.
    _register(db, "c1", "author1")
    assert svc.work_page("c1")["ai_provenance"] == {}

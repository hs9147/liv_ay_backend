"""StudioNodePublish — Work 노드 → 원문 + 원작 도서관 발행. 콘텐츠 생성 포트는 가짜."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.node_publish_service import (
    StudioNodePublishService,
    publish_meta,
    studio_source_text,
)
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

# 발행·평가·등록은 content 구현을 shared 포트로 부르고, 그 등록은 조립 지점의 몫이다.
# 전체 실행에서는 다른 테스트가 조립을 import해 우연히 등록되어 있었다 — 이 파일만
# 단독으로 돌려도 같은 결과가 나오도록 여기서 한 번 조립한다.
import app.entrypoints.studio_api  # noqa: F401,E402


# ── 발행 메타·원문 (순수 함수) ───────────────────────────────

def test_publish_meta_requires_title_and_defaults_synopsis():
    assert publish_meta({"type": "work", "title": " 달빛 ", "is_adult": 1}) == \
        {"title": "달빛", "synopsis": "달빛", "is_adult": True}
    with pytest.raises(AppError):
        publish_meta({"type": "work", "title": ""})
    with pytest.raises(AppError):
        publish_meta({"type": "scene", "title": "x"})


def test_source_text_puts_lore_first_and_scenes_as_chapters_in_order():
    by_id = {"w": {"node_id": "w", "type": "world", "lore_text": "세계 설정"},
             "s2": {"node_id": "s2", "type": "scene", "order": 2, "title": "재회"},
             "s1": {"node_id": "s1", "type": "scene", "order": 1, "title": ""},
             "c": {"node_id": "c", "type": "character"}}
    work = {"refs": [{"node_id": n} for n in ("s2", "w", "s1", "c")]}
    out = studio_source_text(work, by_id, {"s1": {"text": "첫 장면"}, "s2": {"text": "둘째 장면"}})
    assert out == "세계 설정\n\n제1회\n첫 장면\n\n제2회 재회\n둘째 장면"
    from app.domains.canon.segment import split_chapters
    assert [c.title for c in split_chapters(out)] == ["제1회", "제2회 재회"]


def test_source_text_needs_some_body():
    with pytest.raises(AppError):
        studio_source_text({"refs": []}, {}, {})


# ── 서비스 발행 (콘텐츠 생성 포트는 가짜) ─────────────────────

UID = "uid1"


@pytest.fixture
def svc():
    db = FakeDB()
    db.collection("users").document(UID).set({"subscription": {"plan": "pro"}, "nickname": "작가"})
    return StudioNodePublishService(db, FakeSupabase())


def _seed_work(svc):
    g = svc.graph
    c1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "리나"}}))
    c2 = g.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "세라"}}))
    scene_text = ("리나는 창백한 달빛 아래에서 오랜 원수인 세라와 마침내 마주쳤다. "
                  "가슴 깊이 묵혀 두었던 복수의 감정이 조용히, 그러나 뜨겁게 피어올랐다.")
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="scene", order=0,
                                                         data={"title": "조우", "text": scene_text, "summary": "조우"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "kind": "vn", "title": "달빛", "synopsis": "리나의 복수극 이야기입니다",
        "refs": [{"node_id": c1["node_id"]}, {"node_id": c2["node_id"]}, {"node_id": s1["node_id"]}]}))
    return work, c2["node_id"]


def _fake_creator(svc, cid, captured=None):
    def create(db, uid, **kw):
        if captured is not None:
            captured.update(kw)
        db.collection("contents_public").document(cid).set({})
        db.collection("contents_private").document(cid).set({})
        return cid
    return patch("app.shared.content_publishing._creator", create)


def test_publish_sends_source_text_and_sets_marker(svc):
    work, _ = _seed_work(svc)
    captured = {}
    with _fake_creator(svc, "cnt_1", captured):
        out = svc.publish(UID, work["node_id"])

    assert out == {"content_id": "cnt_1", "publish_no": 1, "source_version_no": out["source_version_no"],
                   "status": "building"}
    assert captured["content_id"] is None and captured["title"] == "달빛" and captured["nickname"] == "작가"
    assert captured["text"].startswith("제1회 조우\n리나는 창백한 달빛")
    assert svc.db.collection("contents_public").document("cnt_1").get().to_dict()["managed_by_studio"] is True
    meta = svc.db.collection("contents_private").document("cnt_1").get().to_dict()["studio_meta"]
    assert meta["source_work_id"] == work["node_id"] and meta["publish_no"] == 1
    published = svc.graph.get_node(UID, work["node_id"])["studio"]["published"]
    assert published[0]["content_id"] == "cnt_1"


def test_republish_replaces_the_source_of_the_same_content(svc):
    work, _ = _seed_work(svc)
    with _fake_creator(svc, "cnt_1"):
        svc.publish(UID, work["node_id"])
    captured = {}
    with _fake_creator(svc, "cnt_1", captured):
        out = svc.publish(UID, work["node_id"])
    assert captured["content_id"] == "cnt_1" and out["publish_no"] == 2


def test_publish_rejects_non_work_node(svc):
    ch = svc.graph.create_node(UID, StudioGraphNodeCreateRequest(type="character", data={"static": {"name": "x"}}))
    with pytest.raises(AppError) as e:
        svc.publish(UID, ch["node_id"])
    assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"


# ── 평가·등록 (발행 다음 관문) ───────────────────────────────

def test_evaluate_needs_something_published_first(svc):
    work, _ = _seed_work(svc)
    with pytest.raises(AppError) as e:
        import asyncio
        asyncio.run(svc.evaluate(UID, work["node_id"]))
    assert e.value.code == "STUDIO_WORK_NOT_PUBLISHED"


def test_register_needs_something_published_first(svc):
    work, _ = _seed_work(svc)
    with pytest.raises(AppError) as e:
        svc.register(UID, work["node_id"])
    assert e.value.code == "STUDIO_WORK_NOT_PUBLISHED"


def test_evaluate_and_register_go_to_the_content_implementation(svc):
    """스튜디오는 점수 기준을 갖지 않는다 — content의 판정을 그대로 부른다.

    여기서 확인하는 것은 "무엇을 부르는가"다. 60점 기준·쿨다운·적합성은 저쪽에만
    있고, 이쪽에 사본이 생기면 앱과 스튜디오의 답이 갈린다(결정 32와 같은 이유).
    """
    import asyncio

    work, _ = _seed_work(svc)
    cid = "cnt_9"
    svc.db.collection("contents_public").document(cid).set({})
    svc.db.collection("contents_private").document(cid).set({})
    with _fake_creator(svc, cid):
        svc.publish(UID, work["node_id"])

    seen = {}

    async def _fake_eval(self, author_uid, content_id):
        seen["eval"] = (author_uid, content_id)
        from app.models.content import EvalResponse
        return EvalResponse(total=72, originality=18, immersion=18, character_appeal=18,
                            interactivity=18, is_published=False, is_featured=False,
                            next_evaluation_at=None, message="등록 가능")

    def _fake_register(self, content_id, uid):
        seen["register"] = (uid, content_id)
        return {"status": "registered", "content_id": content_id}

    with patch("app.domains.content.services.content_service.ContentService.evaluate_content", _fake_eval), \
         patch("app.domains.content.services.content_service.ContentService.register_content", _fake_register):
        out = asyncio.run(svc.evaluate(UID, work["node_id"]))
        reg = svc.register(UID, work["node_id"])

    # 발행 이력의 마지막 콘텐츠를 대상으로 부른다.
    assert seen["eval"] == (UID, cid)
    assert seen["register"] == (UID, cid)
    assert out["total"] == 72
    assert reg["status"] == "registered"


def test_the_latest_publication_is_the_one_evaluated(svc):
    """이력이 여럿이면 **마지막** 발행분을 본다.

    재발행은 같은 content_id를 갱신하므로 지금은 첫 항목과 결과가 같지만, 그 사실에
    기대는 코드가 아니다 — 이력을 직접 심어 마지막을 보는지 확인한다.
    """
    import asyncio

    work, _ = _seed_work(svc)
    svc.graph._ref(work["node_id"]).update({"studio": {"published": [
        {"content_id": "cnt_old", "publish_no": 1},
        {"content_id": "cnt_new", "publish_no": 2},
    ]}})

    seen = {}

    def _fake_register(self, content_id, uid):
        seen["content_id"] = content_id
        return {"status": "registered"}

    with patch("app.domains.content.services.content_service.ContentService.register_content", _fake_register):
        svc.register(UID, work["node_id"])
    assert seen["content_id"] == "cnt_new"

    async def _fake_eval(self, author_uid, content_id):
        seen["eval_content_id"] = content_id
        from app.models.content import EvalResponse
        return EvalResponse(total=60, originality=15, immersion=15, character_appeal=15,
                            interactivity=15, is_published=False, is_featured=False,
                            next_evaluation_at=None, message="")

    with patch("app.domains.content.services.content_service.ContentService.evaluate_content", _fake_eval):
        asyncio.run(svc.evaluate(UID, work["node_id"]))
    assert seen["eval_content_id"] == "cnt_new"


def test_cooldown_comes_back_as_an_answer_not_an_error(svc):
    """재평가 쿨다운은 작가가 기다릴 시각을 알아야 하는 상황이지 실패가 아니다.

    스튜디오는 `CooldownError`를 import할 수 없다(도메인 경계). 그래서 content 쪽
    구현이 그것을 답으로 바꿔서 돌려준다.
    """
    import asyncio
    from datetime import datetime, timedelta, timezone

    from app.domains.content.services.content_service import CooldownError

    work, _ = _seed_work(svc)
    cid = "cnt_10"
    svc.db.collection("contents_public").document(cid).set({})
    svc.db.collection("contents_private").document(cid).set({})
    with _fake_creator(svc, cid):
        svc.publish(UID, work["node_id"])

    later = datetime.now(timezone.utc) + timedelta(minutes=42)

    async def _cooldown(self, author_uid, content_id):
        raise CooldownError(later, {"total": 58, "reason": "인물 묘사가 얕다"})

    with patch("app.domains.content.services.content_service.ContentService.evaluate_content", _cooldown):
        out = asyncio.run(svc.evaluate(UID, work["node_id"]))

    assert out["cooldown"] is True
    assert out["total"] == 58
    assert out["next_evaluation_at"] == later.isoformat()


# ── 해제 (결정 5) ────────────────────────────────────────────

def _publish_once(svc, work, content_id):
    with _fake_creator(svc, content_id):
        return svc.publish(UID, work["node_id"])


def test_release_lowers_the_marker_so_the_app_can_edit_again(svc):
    work, _ = _seed_work(svc)
    _publish_once(svc, work, "cnt_r1")
    assert svc.db.collection("contents_public").document("cnt_r1").get().to_dict()["managed_by_studio"] is True

    out = svc.release(UID, work["node_id"])

    assert out["released"] == ["cnt_r1"]
    pub = svc.db.collection("contents_public").document("cnt_r1").get().to_dict()
    assert pub["managed_by_studio"] is False
    # 무엇에서 나왔는지는 남긴다 — 추적(결정 11)과 연결이 끊긴 사실은 별개다.
    priv = svc.db.collection("contents_private").document("cnt_r1").get().to_dict()
    assert priv["studio_meta"]["source_work_id"] == work["node_id"]


def test_release_freezes_a_version_too(svc):
    # 결정 7의 다섯 사건: import·publish·export·release·restore-backup.
    work, _ = _seed_work(svc)
    _publish_once(svc, work, "cnt_rv")
    svc.release(UID, work["node_id"])

    assert [v["event"] for v in svc.graph.list_versions(UID, work["node_id"])] == [
        "publish", "release"]


def test_publishing_after_release_starts_a_new_content(svc):
    """해제 뒤 발행은 **새 content_id**로 나간다 (결정 5).

    옛 발행물은 앱이 편집하는 것이 되었으므로, 스튜디오가 그것을 다시 덮어쓰면
    해제가 아무 뜻도 없어진다.
    """
    work, _ = _seed_work(svc)
    _publish_once(svc, work, "cnt_r2")
    svc.release(UID, work["node_id"])

    out = _publish_once(svc, work, "cnt_r3")

    assert out["content_id"] == "cnt_r3"
    # 새 계보라 회차도 1부터 — 옛 발행물의 회차를 이어받지 않는다.
    assert out["publish_no"] == 1
    assert svc.db.collection("contents_public").document("cnt_r2").get().to_dict()["managed_by_studio"] is False


def test_released_work_has_nothing_left_to_evaluate(svc):
    # 해제한 발행물은 더 이상 이 Work의 것이 아니다 — 평가·등록도 그쪽 소관이다.
    work, _ = _seed_work(svc)
    _publish_once(svc, work, "cnt_r4")
    svc.release(UID, work["node_id"])

    with pytest.raises(AppError) as e:
        svc.register(UID, work["node_id"])
    assert e.value.code == "STUDIO_WORK_NOT_PUBLISHED"


def test_releasing_twice_is_refused_rather_than_silently_repeated(svc):
    work, _ = _seed_work(svc)
    _publish_once(svc, work, "cnt_r5")
    svc.release(UID, work["node_id"])

    with pytest.raises(AppError) as e:
        svc.release(UID, work["node_id"])
    assert e.value.code == "STUDIO_WORK_NOT_PUBLISHED"


def test_deleting_a_published_work_releases_it_first(svc):
    """마커를 남긴 채 Work를 지우면 되돌릴 수 없다 — 내릴 주체가 사라진다.

    삭제 경로가 `release_if_linked`를 먼저 부르는 이유이고, 이 검사는 그 순서가
    실제로 마커를 내리는지를 본다.
    """
    work, _ = _seed_work(svc)
    _publish_once(svc, work, "cnt_r6")

    assert svc.release_if_linked(UID, work["node_id"]) is True
    assert svc.db.collection("contents_public").document("cnt_r6").get().to_dict()["managed_by_studio"] is False


def test_deleting_something_that_was_never_published_releases_nothing(svc):
    work, sera_id = _seed_work(svc)
    assert svc.release_if_linked(UID, work["node_id"]) is False
    assert svc.release_if_linked(UID, sera_id) is False


# ── 발행 전 diff ─────────────────────────────────────────────

from app.domains.studio.services.node_publish_service import diff_against_published  # noqa: E402

_META = {"title": "달빛", "synopsis": "복수극", "is_adult": False}
_PUB = {"title": "달빛", "synopsis": "복수극", "is_adult": False}
_SRC = "설정문\n\n제1회\n첫 씬 본문\n\n제2회\n둘째 씬"


def test_nothing_changed_says_nothing_changed():
    assert diff_against_published(_META, _SRC, _PUB, _SRC) == []


def test_a_reworded_chapter_of_the_same_length_is_still_a_change():
    """길이만 비교하면 이걸 놓친다 — 발행 직전에 가장 하면 안 되는 거짓말이다."""
    reworded = _SRC.replace("첫 씬 본문", "첫 씬 각색")
    assert diff_against_published(_META, reworded, _PUB, _SRC) == \
        [{"field": "chapters", "before": 2, "after": 2, "changed": 1}]


def test_scalar_fields_and_added_chapters_report_both_sides():
    longer = _SRC + "\n\n제3회\n셋째 씬"
    changes = diff_against_published({**_META, "title": "달빛 아래", "is_adult": True}, longer, _PUB, _SRC)
    assert {"field": "title", "from": "달빛", "to": "달빛 아래"} in changes
    assert {"field": "is_adult", "from": False, "to": True} in changes
    assert {"field": "chapters", "before": 2, "after": 3, "changed": 0} in changes


def test_diff_before_the_first_publish_says_so(svc):
    work, _ = _seed_work(svc)
    out = svc.publish_diff(UID, work["node_id"])

    assert out == {"first_publish": True, "changes": []}


# ── 발행물 현황 (커뮤니티 관리) ──────────────────────────────

def _mark_published(svc, work_node_id, content_id, publish_no=1, released_at=None):
    """발행 마커만 세운다 — 발행 자체는 다른 검사가 본다."""
    entry = {"content_id": content_id, "publish_no": publish_no}
    if released_at:
        entry["released_at"] = released_at
    ref = svc.graph._ref(work_node_id)
    work = ref.get().to_dict()
    published = ((work.get("studio") or {}).get("published") or []) + [entry]
    ref.update({"studio": {"published": published}})


def test_publications_reports_hold_with_the_reason(svc):
    # 저작권 보류는 등록은 되지만 공개가 막힌 상태다. 지금까지 작가는 발행을 눌러
    # 봐야만 알 수 있었다 — 응답 코드로만 나왔다.
    work, _ = _seed_work(svc)
    svc.db.collection("contents_public").document("cnt_1").set({
        "title": "달빛", "is_registered": True, "is_published": False,
        "copyright_hold": True, "copyright_note": "3장 삽화 출처 확인 필요",
        "avg_rating": 4.1, "rating_count": 12, "play_count": 300})
    _mark_published(svc, work["node_id"], "cnt_1")

    [row] = svc.publications(UID)
    assert row["copyright_hold"] is True
    assert row["copyright_note"] == "3장 삽화 출처 확인 필요"
    assert row["is_registered"] is True and row["is_published"] is False
    assert row["avg_rating"] == 4.1 and row["rating_count"] == 12 and row["play_count"] == 300
    assert row["work_node_id"] == work["node_id"] and row["publish_no"] == 1


def test_publications_shows_when_the_app_deleted_it(svc):
    # 마커는 서 있는데 문서에 삭제 표시가 붙었다. Studio 화면에는 계속 "발행됨"이었다.
    work, _ = _seed_work(svc)
    svc.db.collection("contents_public").document("cnt_1").set({
        "title": "달빛", "is_registered": True, "is_deleted": True})
    _mark_published(svc, work["node_id"], "cnt_1")

    [row] = svc.publications(UID)
    assert row["is_deleted"] is True and row["missing"] is False


def test_publications_separates_a_missing_document_from_a_deleted_one(svc):
    # 문서가 아예 없는 것은 사고이고, 삭제 표시는 작가가 앱에서 한 일이다.
    work, _ = _seed_work(svc)
    _mark_published(svc, work["node_id"], "cnt_gone")

    [row] = svc.publications(UID)
    assert row["missing"] is True and row["is_deleted"] is False
    assert row["title"] == ""


def test_publications_drops_released_ones(svc):
    # 해제한 발행물은 더 이상 이 Work의 것이 아니다 — 앱이 다시 편집권을 가진다.
    work, _ = _seed_work(svc)
    svc.db.collection("contents_public").document("cnt_1").set({"title": "달빛"})
    _mark_published(svc, work["node_id"], "cnt_1",
                    released_at=datetime(2026, 8, 1, tzinfo=timezone.utc))

    assert svc.publications(UID) == []


def test_publications_is_scoped_to_my_works(svc):
    work, _ = _seed_work(svc)
    svc.db.collection("contents_public").document("cnt_1").set({"title": "달빛"})
    _mark_published(svc, work["node_id"], "cnt_1")

    assert svc.publications("other") == []


def test_publications_is_empty_before_publishing(svc):
    _seed_work(svc)
    assert svc.publications(UID) == []


# ── 전자책 발행 (총괄 확정 2026-08 — studio 산출물 → universe) ──

def test_publish_ebook_builds_chapters_from_scenes_in_order(svc):
    # refs에 뒤섞인 순서로 적어 둔다 — 챕터 순서는 order를 따라야지 refs 순서를
    # 따르면 안 된다(ExportButton과 같은 정렬 기준).
    g = svc.graph
    s2 = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", order=1, data={"title": "2장", "text": "나중 이야기"}))
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", order=0, data={"title": "1장", "text": "먼저 이야기"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "title": "달빛", "refs": [{"node_id": s2["node_id"]}, {"node_id": s1["node_id"]}]}))

    out = svc.publish_ebook(UID, work["node_id"])

    doc = svc.db.collection("ebooks").document(out["content_id"]).get().to_dict()
    assert doc["title"] == "달빛"
    assert [c["title"] for c in doc["chapters"]] == ["1장", "2장"]
    assert [c["text"] for c in doc["chapters"]] == ["먼저 이야기", "나중 이야기"]


def test_publish_ebook_is_private_by_default(svc):
    work, _ = _seed_work(svc)
    out = svc.publish_ebook(UID, work["node_id"])

    doc = svc.db.collection("ebooks").document(out["content_id"]).get().to_dict()
    assert doc["is_public"] is False    # 안전 기본값 — 공개는 universe에서 작가가 켠다


def test_publish_ebook_has_no_evaluation_gate(svc):
    # 발행 함수 자체에 evaluate/register 관문이 없다 — 호출 한 번으로 끝난다.
    work, _ = _seed_work(svc)
    out = svc.publish_ebook(UID, work["node_id"])
    assert set(out.keys()) == {"content_id", "publish_no", "source_version_no"}


def test_publish_ebook_requires_a_title(svc):
    g = svc.graph
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(type="scene", data={"text": "본문"}))
    work = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="work", data={"refs": [{"node_id": s1["node_id"]}]}))
    with pytest.raises(AppError) as e:
        svc.publish_ebook(UID, work["node_id"])
    assert e.value.code == "STUDIO_PUBLISH_VALIDATION"


def test_publish_ebook_requires_at_least_one_scene(svc):
    g = svc.graph
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={"title": "빈 책"}))
    with pytest.raises(AppError) as e:
        svc.publish_ebook(UID, work["node_id"])
    assert e.value.code == "STUDIO_PUBLISH_VALIDATION"


def test_republishing_an_ebook_updates_the_same_content_id(svc):
    work, _ = _seed_work(svc)
    first = svc.publish_ebook(UID, work["node_id"])
    second = svc.publish_ebook(UID, work["node_id"])

    assert second["content_id"] == first["content_id"]
    assert second["publish_no"] == 2


def test_republishing_does_not_reset_visibility(svc):
    # 재발행이 공개 여부를 건드리면 작가 모르게 비공개로 돌아간다.
    work, _ = _seed_work(svc)
    out = svc.publish_ebook(UID, work["node_id"])
    ref = svc.db.collection("ebooks").document(out["content_id"])
    ref.update({"is_public": True})

    svc.publish_ebook(UID, work["node_id"])
    assert ref.get().to_dict()["is_public"] is True


def test_ebook_history_lives_apart_from_vn_history(svc):
    """VN 발행과 전자책 발행이 같은 work 노드의 `studio` 필드를 나눠 쓴다.

    `.update({"studio": {...}})`는 필드 전체를 갈아 끼운다 — 먼저 쓴 쪽의 이력을
    나중 쓴 쪽이 지우면 안 된다. 순서를 바꿔 가며 양쪽 다 확인한다.
    """
    cid = "cnt_vn"
    svc.db.collection("contents_public").document(cid).set({})
    svc.db.collection("contents_private").document(cid).set({})

    work, _ = _seed_work(svc)
    with _fake_creator(svc, cid):
        svc.publish(UID, work["node_id"])
    svc.publish_ebook(UID, work["node_id"])

    node = svc.graph.get_node(UID, work["node_id"])
    studio = node.get("studio") or {}
    assert len(studio.get("published") or []) == 1
    assert len(studio.get("published_ebook") or []) == 1

    # 반대 순서로도: 전자책을 나중에 재발행해도 VN 이력이 남아 있어야 한다.
    svc.publish_ebook(UID, work["node_id"])
    node = svc.graph.get_node(UID, work["node_id"])
    assert len(node["studio"]["published"]) == 1
    assert len(node["studio"]["published_ebook"]) == 2


def test_publish_ebook_denies_other_owner(svc):
    work, _ = _seed_work(svc)
    with pytest.raises(AppPermissionError):
        svc.publish_ebook("other", work["node_id"])


# ── 생성형 AI 산출물 표시 근거 (표시 의무) ───────────────────

def test_ai_provenance_marks_generated_images(svc):
    # `gen_meta`가 곧 증거다 — 생성 프롬프트·과금 기록이 남은 에셋.
    from app.domains.studio.services.node_publish_service import ai_provenance
    by_id = {"a1": {"type": "asset", "gen_meta": {"prompt": "소녀", "style": "anime"}}}
    assert ai_provenance(by_id)["images"] is True


def test_an_asset_without_generation_evidence_is_not_marked_as_ai(svc):
    # gen_meta 없는 asset은 URL만 꽂힌 이상 상태다(이 플랫폼엔 사용자 이미지 업로드
    # 경로가 없다). 그래도 근거 없이 AI로 단정하지 않는다 — 없는 증거를 있다고
    # 하는 쪽이 더 나쁘다.
    from app.domains.studio.services.node_publish_service import ai_provenance
    by_id = {"a1": {"type": "asset", "gcs_url": "https://x/mine.png"}}
    assert ai_provenance(by_id)["images"] is False


def test_ai_provenance_marks_extracted_nodes(svc):
    from app.domains.studio.services.node_publish_service import ai_provenance
    by_id = {"s1": {"type": "scene", "origin": {"kind": "ai_extract"}}}
    assert ai_provenance(by_id)["text_ai_assisted"] is True


def test_hand_written_nodes_are_not_marked(svc):
    # 손으로 쓴 씬은 origin이 없다. 작가가 쓴 글을 AI 생성으로 표시하지 않는다.
    from app.domains.studio.services.node_publish_service import ai_provenance
    by_id = {"s1": {"type": "scene", "origin": None, "title": "직접 쓴 씬"}}
    assert ai_provenance(by_id) == {"images": False, "text_ai_assisted": False}


def test_extract_stamps_origin_on_every_node_it_makes(svc):
    """추출로 생긴 노드에 표시 근거가 남는가 — 없으면 발행 때 셀 것이 없다."""
    g = svc.graph
    node = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", data={"title": "추출된 씬"}), origin={"kind": "ai_extract"})
    assert node["origin"] == {"kind": "ai_extract"}


def test_origin_cannot_be_set_through_the_rest_payload(svc):
    """작성자가 표시 근거를 위조하거나 지울 수 없어야 한다.

    사용자가 통제할 수 있는 표시는 표시가 아니다 — `_FIELDS`에 없으므로 데이터로
    넣으면 거절된다.
    """
    g = svc.graph
    with pytest.raises(AppError) as e:
        g.create_node(UID, StudioGraphNodeCreateRequest(
            type="scene", data={"title": "위조 시도", "origin": None}))
    assert e.value.code == "STUDIO_NODE_UNKNOWN_FIELDS"


def test_publish_ebook_carries_provenance_to_the_published_document(svc):
    # 발행 경계를 넘지 않으면 universe는 표시할 근거가 없다.
    g = svc.graph
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", order=0, data={"title": "1장", "text": "본문"}),
        origin={"kind": "ai_extract"})
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "title": "달빛", "refs": [{"node_id": s1["node_id"]}]}))

    out = svc.publish_ebook(UID, work["node_id"])

    doc = svc.db.collection("ebooks").document(out["content_id"]).get().to_dict()
    assert doc["ai_provenance"] == {"images": False, "text_ai_assisted": True}


def test_republishing_recomputes_provenance(svc):
    """AI를 뺀 판을 다시 냈는데 표시가 남아 있으면 그것도 틀린 표시다."""
    g = svc.graph
    s1 = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", order=0, data={"title": "1장", "text": "본문"}),
        origin={"kind": "ai_extract"})
    work = g.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={
        "title": "달빛", "refs": [{"node_id": s1["node_id"]}]}))
    out = svc.publish_ebook(UID, work["node_id"])
    ref = svc.db.collection("ebooks").document(out["content_id"])
    assert ref.get().to_dict()["ai_provenance"]["text_ai_assisted"] is True

    # 손으로 쓴 씬으로 갈아 끼우고 재발행.
    s2 = g.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", order=0, data={"title": "1장", "text": "직접 씀"}))
    g.update_node(UID, work["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=g.get_node(UID, work["node_id"])["updated_at"],
        data={"refs": [{"node_id": s2["node_id"]}]}))

    svc.publish_ebook(UID, work["node_id"])
    assert ref.get().to_dict()["ai_provenance"]["text_ai_assisted"] is False


# ── 웹툰 발행 (D-f 해소 2026-08 — 클라이언트가 굽고 서버가 검증) ──

PAGES = [{"page_no": 1, "url": "https://x/p1.webp", "width": 800, "bytes": 100},
         {"page_no": 2, "url": "https://x/p2.webp", "width": 800, "bytes": 100}]


def _swept():
    """청소는 저장소를 만진다 — 발행 시험이 네트워크를 타지 않게 막아 둔다."""
    return patch(
        "app.domains.studio.services.upload_grant_service"
        ".StudioUploadGrantService.sweep_other_sessions",
        return_value=0)


class _Both:
    """확인 통과 + 청소 차단을 한 번에."""

    def __init__(self, *cms):
        self._cms = cms

    def __enter__(self):
        self._entered = [c.__enter__() for c in self._cms]
        return self._entered[0]

    def __exit__(self, *exc):
        for c in reversed(self._cms):
            c.__exit__(*exc)
        return False


def _verified(pages=PAGES):
    """올라온 페이지 확인을 통과한 셈 친다 — 저장소는 여기서 볼 것이 아니다."""
    return _Both(patch(
        "app.domains.studio.services.upload_grant_service"
        ".StudioUploadGrantService.verify_comic_pages",
        return_value=pages), _swept())


def _comic_work(svc, **data):
    return svc.graph.create_node(UID, StudioGraphNodeCreateRequest(
        type="work", data={"title": "달빛", **data}))


def test_publish_comic_writes_the_pages_it_verified(svc):
    work = _comic_work(svc)
    with _verified():
        out = svc.publish_comic(UID, work["node_id"], "sess1", 2)

    doc = svc.db.collection("comics").document(out["content_id"]).get().to_dict()
    assert [p["url"] for p in doc["pages"]] == ["https://x/p1.webp", "https://x/p2.webp"]
    assert out["page_count"] == 2


def test_publish_comic_carries_the_layout_the_author_chose(svc):
    work = _comic_work(svc, publish_settings={"comic_layout": "comics"})
    with _verified():
        out = svc.publish_comic(UID, work["node_id"], "sess1", 2)
    doc = svc.db.collection("comics").document(out["content_id"]).get().to_dict()
    assert doc["layout"] == "comics"


def test_publish_comic_is_private_by_default(svc):
    # 안전 기본값 — 공개는 universe에서 작가가 켠다.
    work = _comic_work(svc)
    with _verified():
        out = svc.publish_comic(UID, work["node_id"], "sess1", 2)
    doc = svc.db.collection("comics").document(out["content_id"]).get().to_dict()
    assert doc["is_public"] is False


def test_publish_comic_requires_a_title(svc):
    work = svc.graph.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={}))
    with _verified(), pytest.raises(AppError) as e:
        svc.publish_comic(UID, work["node_id"], "sess1", 2)
    assert e.value.code == "STUDIO_PUBLISH_VALIDATION"


def test_publish_comic_refuses_a_node_that_is_not_a_work(svc):
    scene = svc.graph.create_node(UID, StudioGraphNodeCreateRequest(
        type="scene", data={"text": "본문"}))
    with _verified(), pytest.raises(AppError) as e:
        svc.publish_comic(UID, scene["node_id"], "sess1", 2)
    assert e.value.code == "STUDIO_NODE_TYPE_MISMATCH"


def test_publishing_again_updates_the_same_comic(svc):
    work = _comic_work(svc)
    with _verified():
        first = svc.publish_comic(UID, work["node_id"], "sess1", 2)
        second = svc.publish_comic(UID, work["node_id"], "sess2", 2)
    assert second["content_id"] == first["content_id"]
    assert second["publish_no"] == 2


def test_republishing_does_not_close_what_the_author_opened(svc):
    # 공개 여부는 universe에서 작가가 정한 값이다 — 재발행이 조용히 되돌리면 안 된다.
    work = _comic_work(svc)
    with _verified():
        out = svc.publish_comic(UID, work["node_id"], "sess1", 2)
        ref = svc.db.collection("comics").document(out["content_id"])
        ref.update({"is_public": True})
        svc.publish_comic(UID, work["node_id"], "sess2", 2)
    assert ref.get().to_dict()["is_public"] is True


def test_a_failed_verification_publishes_nothing(svc):
    work = _comic_work(svc)
    with patch("app.domains.studio.services.upload_grant_service"
               ".StudioUploadGrantService.verify_comic_pages",
               side_effect=AppError("UNIVERSE_UPLOAD_MISSING")):
        with pytest.raises(AppError) as e:
            svc.publish_comic(UID, work["node_id"], "sess1", 2)
    assert e.value.code == "UNIVERSE_UPLOAD_MISSING"
    # 확인을 통과하지 못한 것이 문서로 남으면 안 된다.
    assert list(svc.db.collection("comics").stream()) == []


def test_publish_comic_keeps_its_history_apart_from_the_vn_one(svc):
    # 섞이면 `_live_publications`가 웹툰 content_id를 contents_public으로 찾는다.
    work = _comic_work(svc)
    with _verified():
        svc.publish_comic(UID, work["node_id"], "sess1", 2)
    stored = svc.graph.get_node(UID, work["node_id"])
    assert (stored.get("studio") or {}).get("published_comic")
    assert not (stored.get("studio") or {}).get("published")


# ── 쇼츠 발행 (웹툰과 같은 길, 산출물이 파일 하나) ──────────────

VIDEO = {"url": "https://x/v.webm", "content_type": "video/webm", "bytes": 5000}


def _video_verified(video=VIDEO):
    return _Both(patch(
        "app.domains.studio.services.upload_grant_service"
        ".StudioUploadGrantService.verify_reel_video",
        return_value=video), _swept())


def test_publish_reel_stores_the_verified_video(svc):
    work = _comic_work(svc)
    with _video_verified():
        out = svc.publish_reel(UID, work["node_id"], "sess1", "video/webm", 42.5)
    doc = svc.db.collection("reels").document(out["content_id"]).get().to_dict()
    assert doc["video_url"] == "https://x/v.webm"
    assert doc["video_type"] == "video/webm"


def test_publish_reel_marks_the_duration_as_declared(svc):
    """서버는 영상을 재지 않는다 — 필드 이름이 그 사실을 말해야 한다.

    잰 값처럼 저장하면 universe가 그걸 믿고 쓰고, 틀린 길이가 재생 결정을 흔든다.
    """
    work = _comic_work(svc)
    with _video_verified():
        out = svc.publish_reel(UID, work["node_id"], "sess1", "video/webm", 42.5)
    doc = svc.db.collection("reels").document(out["content_id"]).get().to_dict()
    assert doc["declared_duration_seconds"] == 42.5
    assert "duration_seconds" not in doc


def test_publish_reel_is_private_by_default(svc):
    work = _comic_work(svc)
    with _video_verified():
        out = svc.publish_reel(UID, work["node_id"], "sess1", "video/webm", 10)
    doc = svc.db.collection("reels").document(out["content_id"]).get().to_dict()
    assert doc["is_public"] is False


def test_publish_reel_requires_a_title(svc):
    work = svc.graph.create_node(UID, StudioGraphNodeCreateRequest(type="work", data={}))
    with _video_verified(), pytest.raises(AppError) as e:
        svc.publish_reel(UID, work["node_id"], "sess1", "video/webm", 10)
    assert e.value.code == "STUDIO_PUBLISH_VALIDATION"


def test_publishing_a_reel_again_updates_the_same_one(svc):
    work = _comic_work(svc)
    with _video_verified():
        first = svc.publish_reel(UID, work["node_id"], "s1", "video/webm", 10)
        second = svc.publish_reel(UID, work["node_id"], "s2", "video/webm", 12)
    assert second["content_id"] == first["content_id"]
    assert second["publish_no"] == 2


def test_a_failed_video_verification_publishes_nothing(svc):
    work = _comic_work(svc)
    with patch("app.domains.studio.services.upload_grant_service"
               ".StudioUploadGrantService.verify_reel_video",
               side_effect=AppError("UNIVERSE_UPLOAD_MISSING")):
        with pytest.raises(AppError):
            svc.publish_reel(UID, work["node_id"], "sess1", "video/webm", 10)
    assert list(svc.db.collection("reels").stream()) == []


def test_reel_and_comic_histories_do_not_share_a_shelf(svc):
    # 한 Work가 웹툰과 쇼츠를 둘 다 낼 수 있다 — 이력이 섞이면 회차가 서로를 민다.
    work = _comic_work(svc)
    with _verified(), _video_verified():
        svc.publish_comic(UID, work["node_id"], "s1", 2)
        svc.publish_reel(UID, work["node_id"], "s2", "video/webm", 10)
    studio = svc.graph.get_node(UID, work["node_id"]).get("studio") or {}
    assert len(studio["published_comic"]) == 1
    assert len(studio["published_reel"]) == 1


def test_publishing_sweeps_the_sessions_it_did_not_publish(svc):
    """옛 회차와 버리고 간 시도는 다음 발행 때 함께 쓸려 나간다 (스키마 U-1·U-3)."""
    work = _comic_work(svc)
    with patch("app.domains.studio.services.upload_grant_service"
               ".StudioUploadGrantService.verify_comic_pages", return_value=PAGES), \
         patch("app.domains.studio.services.upload_grant_service"
               ".StudioUploadGrantService.sweep_other_sessions", return_value=3) as sweep:
        svc.publish_comic(UID, work["node_id"], "sess_new", 2)

    sweep.assert_called_once_with(UID, "comics", work["node_id"], "sess_new")


def test_a_reel_publish_sweeps_its_own_kind(svc):
    # 웹툰과 쇼츠는 다른 자리에 쌓인다 — 서로를 지우면 안 된다.
    work = _comic_work(svc)
    with patch("app.domains.studio.services.upload_grant_service"
               ".StudioUploadGrantService.verify_reel_video", return_value=VIDEO), \
         patch("app.domains.studio.services.upload_grant_service"
               ".StudioUploadGrantService.sweep_other_sessions", return_value=0) as sweep:
        svc.publish_reel(UID, work["node_id"], "sess_new", "video/webm", 10)

    sweep.assert_called_once_with(UID, "reels", work["node_id"], "sess_new")



def test_provenance_stays_in_the_studio(svc):
    """세계에서 거둔 출처는 작가의 작업 기록이다 — 발행물에는 안 나간다."""
    g = svc.graph
    prov = {"source": "orrery", "world": "secret-world", "event_ids": [42],
            "harvested_at": "2026-11-23T00:00:00Z", "member": "noe"}
    work, _ = _seed_work(svc)
    world = g.create_node(UID, StudioGraphNodeCreateRequest(type="world", data={
        "lore_text": "달의 도시", "provenance": prov}))
    event = g.create_node(UID, StudioGraphNodeCreateRequest(type="event", data={
        "name": "조우", "provenance": prov}))
    for ref in work["refs"]:
        node = g.get_node(UID, ref["node_id"])
        g.update_node(UID, ref["node_id"], StudioGraphNodeUpdateRequest(
            base_updated_at=node["updated_at"], data={"provenance": prov}))
    work = g.get_node(UID, work["node_id"])
    g.update_node(UID, work["node_id"], StudioGraphNodeUpdateRequest(
        base_updated_at=work["updated_at"],
        data={"refs": work["refs"] + [{"node_id": world["node_id"]}, {"node_id": event["node_id"]}]}))
    cid = "cnt_1"
    svc.db.collection("contents_public").document(cid).set({})
    svc.db.collection("contents_private").document(cid).set({})

    captured = {}
    with _fake_creator(svc, cid, captured):
        svc.publish(UID, work["node_id"])

    import json as _json
    dumped = _json.dumps(captured, ensure_ascii=False)
    assert "provenance" not in dumped and "secret-world" not in dumped

"""생성형 AI 산출물 표시 근거 — 앱 생성 경로 (총괄 확정 2026-08).

Studio 발행은 노드를 훑어 계산하고(`node_publish_service.ai_provenance`), 앱은
이미지를 만들 때마다 축을 켠다. **같은 필드를 두 경로가 쓰므로** 축 이름이 갈리면
소비 표면이 한쪽만 읽는다 — 그래서 정의를 `app/shared/ai_provenance.py` 하나에 둔다.
"""
import pytest

from app.shared.ai_provenance import (
    FIELD,
    IMAGES,
    TEXT_AI_ASSISTED,
    empty,
    mark_images,
)
from tests.test_community_service import FakeDb

CID = "cnt_1"


@pytest.fixture
def db():
    fake = FakeDb()
    fake.collections.setdefault("contents_public", {})[CID] = {"content_id": CID}
    return fake


def test_marking_images_turns_only_that_axis_on(db):
    mark_images(db, CID)
    assert db.collections["contents_public"][CID][FIELD] == {
        IMAGES: True, TEXT_AI_ASSISTED: False}


def test_marking_images_does_not_erase_the_text_axis(db):
    """표지를 새로 뽑았다고 텍스트 축이 꺼지면 그건 표시를 지우는 것이다.

    Firestore의 `.update({FIELD: {...}})`는 그 필드 **전체를 갈아 끼운다** — 파이썬에서
    먼저 합치지 않으면 형제 축이 사라진다(발행 이력에서 한 번 당한 자리와 같은 함정).
    """
    db.collections["contents_public"][CID][FIELD] = {
        IMAGES: False, TEXT_AI_ASSISTED: True}

    mark_images(db, CID)

    assert db.collections["contents_public"][CID][FIELD] == {
        IMAGES: True, TEXT_AI_ASSISTED: True}


def test_marking_twice_is_harmless(db):
    mark_images(db, CID)
    mark_images(db, CID)
    assert db.collections["contents_public"][CID][FIELD][IMAGES] is True


def test_marking_a_content_that_is_not_there_does_nothing(db):
    # 생성은 성공했는데 콘텐츠가 지워진 경우. 표시 때문에 생성이 실패하면 안 된다.
    mark_images(db, "cnt_gone")
    assert "cnt_gone" not in db.collections["contents_public"]


def test_empty_names_both_axes(db):
    # 축이 늘 때 여기부터 깨지도록 — 새 축을 empty()에 안 넣으면 이 검사가 잡는다.
    assert set(empty()) == {IMAGES, TEXT_AI_ASSISTED}
    assert all(v is False for v in empty().values())


# ── 앱 생성 경로가 실제로 연결돼 있는가 ──────────────────────
#
# 위 검사는 헬퍼만 본다. 헬퍼가 맞아도 **부르지 않으면** 표시는 없다 — 이미지가
# 콘텐츠로 들어가는 자리를 열거해 확인한다. 씬 이미지는 일부러 빠져 있다(플레이어가
# 만드는 것이라 작가 콘텐츠에 기록하면 남의 생성을 작가 것으로 적게 된다).

def test_the_author_facing_image_paths_all_mark_the_content():
    import inspect
    from app.domains.media.services import image_gen_service as mod

    for name in ("generate_character", "generate_character_closeup",
                 "generate_cover", "apply_media"):
        src = inspect.getsource(getattr(mod.ImageGenService, name))
        assert "mark_images(" in src, f"{name}이 표시를 남기지 않는다"


def test_the_player_scene_image_path_does_not_mark_the_content():
    """씬 이미지는 플레이어가 자기 세션에서 만든다.

    그걸로 작가 콘텐츠에 "AI 이미지 포함"을 켜면 남의 생성을 작가 것으로 적는 셈이다.
    `_save_media_metadata`를 공통 choke point로 쓰지 않은 이유가 이것이다.
    """
    import inspect
    from app.domains.media.services import image_gen_service as mod

    src = inspect.getsource(mod.ImageGenService._save_media_metadata)
    assert "mark_images(" not in src


def test_every_media_library_record_says_it_is_ai_generated():
    import inspect
    from app.domains.media.services import image_gen_service, video_gen_service

    for mod, cls in ((image_gen_service, "ImageGenService"),
                     (video_gen_service, "VideoGenService")):
        src = inspect.getsource(getattr(getattr(mod, cls), "_save_media_metadata"))
        assert '"ai_generated": True' in src, cls

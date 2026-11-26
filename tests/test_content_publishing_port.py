"""스튜디오 발행 → 콘텐츠 생성 포트의 배선 계약.

studio가 content를 직접 import하지 않는 대신, 조립 지점(entrypoints)이 구현을
등록한다. 스튜디오 발행은 content 라우터를 마운트하지 않는 studio-api 배포
단위에서 돌아가므로, "content_service가 import되면 등록된다" 같은 부수효과에
기대면 그 배포에서만 런타임에 깨진다. 여기서 배포 단위 기준으로 고정한다.
"""
from unittest.mock import MagicMock, patch

import pytest

import app.shared.content_publishing as port


def test_studio_api_wires_the_port():
    """스튜디오 발행이 도는 배포 단위가 구현을 등록해야 한다.
    (이 테스트가 잡은 실제 회귀: 등록이 content_service import 부수효과였을 때
     content 라우터가 없는 studio-api에서는 등록이 일어나지 않았다)"""
    import app.entrypoints.studio_api  # noqa: F401

    assert port._creator is not None


def test_studio_api_registers_the_canon_creator():
    """발행 포트의 구현은 원작 도서관(원문 업로드 + 백그라운드 짓기)이다."""
    import app.entrypoints.studio_api  # noqa: F401
    from app.domains.canon.service import create_for_studio

    assert port._creator is create_for_studio


def test_port_passes_every_field_through():
    seen = {}

    def fake(db, uid, **kw):
        seen.update(uid=uid, **kw)
        return "c-1"
    with patch.object(port, "_creator", fake):
        cid = port.create_content(MagicMock(), "u1", content_id=None, title="t", synopsis="s",
                                  is_adult=False, text="원문", nickname="n")
    assert cid == "c-1"
    assert seen == {"uid": "u1", "content_id": None, "title": "t", "synopsis": "s", "is_adult": False,
                    "text": "원문", "nickname": "n"}


def test_unregistered_port_fails_loudly():
    """미등록은 조립 실패다 — 조용히 넘기지 않고 즉시 드러나야 한다."""
    original = port._creator
    port._creator = None
    try:
        with pytest.raises(RuntimeError, match="content creator not registered"):
            port.create_content(MagicMock(), "u1", content_id=None, title="t", synopsis="",
                                is_adult=False, text="x")
    finally:
        port._creator = original


def test_content_service_does_not_register_itself():
    """등록은 조립 지점의 책임이다. content_service가 import 부수효과로 등록하면
    배포 단위별 차이가 가려져 studio-api에서만 깨지는 상황이 다시 생긴다."""
    from pathlib import Path

    import app.domains.content.services.content_service as mod

    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert "register_content_creator" not in source


def test_studio_publish_does_not_import_content_directly():
    """경계 계약의 핵심 — 이 파일에 content 도메인 import가 다시 들어오면 실패한다.
    (import-linter도 잡지만, 여기서 의도를 코드로 남긴다)"""
    from pathlib import Path

    import app.domains.studio.services.node_publish_service as mod

    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert "app.domains.content" not in source

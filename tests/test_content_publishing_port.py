"""스튜디오 발행 → 콘텐츠 생성 포트의 배선 계약.

studio가 content를 직접 import하지 않는 대신 content가 자기 구현을 등록한다.
등록은 content_service import 시점의 부수효과라, 그 연결이 끊기면 발행이
런타임에야 깨진다. 여기서 계약으로 고정한다.
"""
from unittest.mock import MagicMock, patch

import pytest

import app.shared.content_publishing as port


def test_importing_content_service_registers_the_creator():
    import app.domains.content.services.content_service  # noqa: F401

    assert port._creator is not None


def test_port_delegates_to_content_service():
    import app.domains.content.services.content_service as content_service

    req = MagicMock()
    with patch.object(
        content_service.ContentService, "create_content", return_value="c-1",
    ) as create:
        content_id = port.create_content(MagicMock(), "u1", req, {"nickname": "n"})

    assert content_id == "c-1"
    create.assert_called_once_with("u1", req, user_data={"nickname": "n"})


def test_unregistered_port_fails_loudly():
    """미등록은 조립 실패다 — 조용히 None을 만들지 않고 즉시 드러나야 한다."""
    original = port._creator
    port._creator = None
    try:
        with pytest.raises(RuntimeError, match="content creator not registered"):
            port.create_content(MagicMock(), "u1", MagicMock())
    finally:
        port._creator = original


def test_studio_publish_does_not_import_content_directly():
    """경계 계약의 핵심 — 이 파일에 content 도메인 import가 다시 들어오면 실패한다.
    (import-linter도 잡지만, 여기서 의도를 코드로 남긴다)"""
    from pathlib import Path

    import app.domains.studio.services.node_publish_service as mod

    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert "app.domains.content" not in source

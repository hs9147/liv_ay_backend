"""media가 game을 되짚어 부르지 않는다.

두 자리가 media→game 역참조를 만들고 있었다. **둘 다 남의 도메인 private을 건너와
부르는 것**이라, 그쪽이 이름이나 저장 구조를 바꿔도 이쪽은 모르고 조용히 틀린다.

- 대사→목소리 배정은 game이 씬을 만들 때 이미 계산해 얹어 둔다. 읽기만 한다.
- 멀티 배경 저장 위치는 game의 것이다. 포트로 뒤집어 game이 자기를 등록한다.
"""
import asyncio
import logging

import pytest

from app.shared import multi_display_scene as port


class FakeDoc:
    exists = False

    def to_dict(self):
        return {}


class FakeRef:
    def get(self):
        return FakeDoc()


class FakeCollection:
    def document(self, _id):
        return FakeRef()


class FakeDB:
    def collection(self, _name):
        return FakeCollection()


# ── 대사→목소리: 계산하지 않고 읽는다 ────────────────────────────

def _merge(scene: dict):
    from app.domains.media.services.video_gen_service import VideoGenService

    svc = VideoGenService.__new__(VideoGenService)
    svc.db = FakeDB()
    return asyncio.run(
        svc._merge_tts_audio("https://cdn/original.mp4", scene, "c1", "path/x.mp4")
    )


def test_대사가_없으면_원본을_그대로_돌려준다():
    assert _merge({}) == "https://cdn/original.mp4"


def test_대사는_있는데_배정이_없으면_경고를_남긴다(caplog):
    """씬이 display_scene 없이 저장된 경우다 — 조용히 소리가 빠지면 아무도 모른다."""
    with caplog.at_level(logging.WARNING):
        result = _merge({"dialogue": [{"speech": "안녕"}]})

    assert result == "https://cdn/original.mp4"
    assert "tts_configs" in caplog.text


def test_대사도_배정도_없으면_경고하지_않는다(caplog):
    """대사 없는 씬은 정상이다. 정상을 경고로 남기면 진짜 경고가 묻힌다."""
    with caplog.at_level(logging.WARNING):
        _merge({"dialogue": []})

    assert "tts_configs" not in caplog.text


def test_배정은_씬에서_읽는다_다시_계산하지_않는다(monkeypatch):
    """game의 private 계산기를 건너와 부르던 자리다."""
    from app.domains.media.services import video_gen_service as mod

    used = {}

    class FakeTTS:
        async def synthesize(self, **kwargs):
            used.update(kwargs)
            raise RuntimeError("stop here — 읽었는지만 본다")

    monkeypatch.setattr(mod, "TTSService", FakeTTS, raising=False)
    monkeypatch.setitem(
        __import__("sys").modules,
        "app.domains.media.services.tts_service",
        type("M", (), {"TTSService": FakeTTS}),
    )

    scene = {"tts_configs": [{
        "text": "미리 계산된 대사", "tone": "calm", "pitch": 0, "speed": 1.0,
        "language": "ko", "gender": "female", "age_group": "adult",
    }]}

    with pytest.raises(RuntimeError):
        _merge(scene)

    assert used["text"] == "미리 계산된 대사"


# ── 멀티 배경: 포트로 뒤집는다 ──────────────────────────────────

@pytest.fixture(autouse=True)
def restore_port():
    before = port._updater
    yield
    port._updater = before


def test_등록되지_않았으면_조용히_넘긴다(caplog):
    """배경 갱신은 그림 생성의 곁가지다 — 없는 조립 때문에 생성을 실패시키지 않는다.

    **넘어간 것과 터진 것을 가른다.** 둘 다 던지지 않으므로, 경고가 남았는지로 본다 —
    없는 등록을 부르고 예외를 삼키는 것은 넘어간 것이 아니다."""
    port._updater = None

    with caplog.at_level(logging.WARNING):
        port.update_multi_background(FakeDB(), "inst", "u1", "https://cdn/bg.png")

    assert caplog.text == ""


def test_등록된_구현에_그대로_넘긴다():
    seen = {}
    port.register_multi_background_updater(
        lambda db, instance_id, uid, image_url: seen.update(
            instance_id=instance_id, uid=uid, image_url=image_url)
    )

    port.update_multi_background(FakeDB(), "inst", "u1", "https://cdn/bg.png")

    assert seen == {"instance_id": "inst", "uid": "u1", "image_url": "https://cdn/bg.png"}


def test_구현이_실패해도_그림은_이미_만들어졌다():
    def boom(db, instance_id, uid, image_url):
        raise ValueError("firestore down")

    port.register_multi_background_updater(boom)

    port.update_multi_background(FakeDB(), "inst", "u1", "https://cdn/bg.png")  # 던지지 않는다


def test_game이_자기를_등록한다():
    """포트만 있고 등록이 없으면 배경이 영영 안 바뀌는데 아무 오류도 안 난다.

    이미 import된 모듈은 다시 import해도 아무 일이 없어서, 그냥 import하고 확인하면
    **검사 순서에 따라 통과한다.** 다시 불러와 모듈 본문을 실제로 태운다."""
    import importlib

    from app.domains.game.services import party_service

    port._updater = None
    importlib.reload(party_service)

    assert port._updater is party_service._set_display_scene_background

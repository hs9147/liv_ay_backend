from app.services.game_service import GameService

PROTAGONIST_ID = "char_hero"
SIDE_ID = "char_side"


def _service() -> GameService:
    return GameService(db=None)


def _audio_settings(**overrides):
    base = {
        "theme_bgm": {"url": "theme.mp3"},
        "character_bgm": {
            PROTAGONIST_ID: {
                "희": {"url": "hero_joy.mp3"},
                "노": {"url": "hero_anger.mp3"},
            },
            SIDE_ID: {"희": {"url": "side_joy.mp3"}},
        },
    }
    base.update(overrides)
    return base


def _scene(mood: str = "happy", cid: str = PROTAGONIST_ID):
    return {
        "characters_on_scene": [
            {"character_id": cid, "current_state": {"mood": mood}},
        ],
    }


def _characters():
    return [
        {"character_id": PROTAGONIST_ID, "is_protagonist": True},
        {"character_id": SIDE_ID, "is_protagonist": False},
    ]


def test_protagonist_mood_matched_theme_wins():
    svc = _service()
    hint = svc._compute_bgm_hint(_audio_settings(), {}, _scene("happy"), _characters())
    assert hint == {"track_type": "character", "url": "hero_joy.mp3", "action": "play"}


def test_falls_back_to_protagonist_other_emotion_before_main_theme():
    # 주인공 mood는 "sad"(애)지만 애 트랙이 없음 -> 주인공의 다른 감정 트랙(희)으로 폴백.
    # 사이드 캐릭터의 트랙("side_joy.mp3")은 절대 선택되지 않아야 한다.
    svc = _service()
    hint = svc._compute_bgm_hint(_audio_settings(), {}, _scene("sad"), _characters())
    assert hint == {"track_type": "character", "url": "hero_joy.mp3", "action": "play"}


def test_falls_back_to_main_theme_when_protagonist_has_no_bgm():
    svc = _service()
    audio_settings = _audio_settings(character_bgm={
        SIDE_ID: {"희": {"url": "side_joy.mp3"}},
    })
    hint = svc._compute_bgm_hint(audio_settings, {}, _scene("happy"), _characters())
    assert hint == {"track_type": "theme", "url": "theme.mp3", "action": "play"}


def test_event_bgm_still_takes_priority_over_character_bgm():
    svc = _service()
    audio_settings = _audio_settings(event_bgm={"ev1": {"url": "event.mp3"}})
    layer2 = {"world_state": {"active_event_ids": ["ev1"]}}
    hint = svc._compute_bgm_hint(audio_settings, layer2, _scene("happy"), _characters())
    assert hint == {"track_type": "event", "url": "event.mp3", "action": "play"}

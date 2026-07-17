from app.domains.game.services.game_service import GameService

PROTAGONIST_ID = "char_hero"
SIDE_ID = "char_side"


def _service() -> GameService:
    return GameService(db=None)


def _audio_settings(**overrides):
    base = {
        "theme_bgm": {"url": "theme.mp3"},
        "character_bgm": {
            PROTAGONIST_ID: {"희": {"url": "hero_joy.mp3"}},
            SIDE_ID: {
                "노": {"url": "side_anger.mp3"},
                "희": {"url": "side_joy.mp3"},
            },
        },
    }
    base.update(overrides)
    return base


def _characters():
    return [
        {"character_id": PROTAGONIST_ID, "is_protagonist": True},
        {"character_id": SIDE_ID, "is_protagonist": False},
    ]


def test_stage_central_character_wins_over_protagonist():
    # 사이드 캐릭터가 이번 턴 무대 중앙(center front)을 차지 -> '사건의 중심 인물'은
    # 사이드 캐릭터. 주인공은 배경(background)이라 후순위로도 선택되지 않는다.
    svc = _service()
    scene = {
        "characters_on_scene": [
            {"character_id": PROTAGONIST_ID, "current_state": {"mood": "happy", "position": "background"}},
            {"character_id": SIDE_ID, "current_state": {"mood": "angry", "position": "center front"}},
        ],
    }
    hint = svc._compute_bgm_hint(_audio_settings(), {}, scene, _characters())
    assert hint == {"track_type": "character", "url": "side_anger.mp3", "action": "play"}


def test_falls_back_to_central_characters_other_emotion_before_main_theme():
    # 중심 인물(사이드)의 mood는 "sad"(애)지만 애 트랙이 없음 -> 같은 인물의 다른 감정
    # 트랙(희)으로 폴백. 주인공의 트랙("hero_joy.mp3")은 선택되지 않아야 한다.
    svc = _service()
    scene = {
        "characters_on_scene": [
            {"character_id": PROTAGONIST_ID, "current_state": {"mood": "happy", "position": "left rear"}},
            {"character_id": SIDE_ID, "current_state": {"mood": "sad", "position": "center front"}},
        ],
    }
    hint = svc._compute_bgm_hint(_audio_settings(), {}, scene, _characters())
    assert hint == {"track_type": "character", "url": "side_joy.mp3", "action": "play"}


def test_falls_back_to_protagonist_when_no_position_info():
    # position 정보가 전혀 없으면(모두 background이거나 미설정) 주인공을 최후순위 폴백으로 사용.
    svc = _service()
    scene = {
        "characters_on_scene": [
            {"character_id": PROTAGONIST_ID, "current_state": {"mood": "happy"}},
            {"character_id": SIDE_ID, "current_state": {"mood": "angry", "position": "background"}},
        ],
    }
    hint = svc._compute_bgm_hint(_audio_settings(), {}, scene, _characters())
    assert hint == {"track_type": "character", "url": "hero_joy.mp3", "action": "play"}


def test_falls_back_to_main_theme_when_central_character_has_no_bgm():
    svc = _service()
    scene = {
        "characters_on_scene": [
            {"character_id": "char_unscored", "current_state": {"mood": "happy", "position": "center front"}},
        ],
    }
    hint = svc._compute_bgm_hint(_audio_settings(), {}, scene, _characters())
    assert hint == {"track_type": "theme", "url": "theme.mp3", "action": "play"}


def test_event_bgm_still_takes_priority_over_character_bgm():
    svc = _service()
    audio_settings = _audio_settings(event_bgm={"ev1": {"url": "event.mp3"}})
    layer2 = {"world_state": {"active_event_ids": ["ev1"]}}
    scene = {
        "characters_on_scene": [
            {"character_id": SIDE_ID, "current_state": {"mood": "angry", "position": "center front"}},
        ],
    }
    hint = svc._compute_bgm_hint(audio_settings, layer2, scene, _characters())
    assert hint == {"track_type": "event", "url": "event.mp3", "action": "play"}

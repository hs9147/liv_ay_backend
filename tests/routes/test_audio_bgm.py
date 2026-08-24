import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.entrypoints.media_api import app  # media 라우트는 media-api가 가진다
from app.core.dependencies import get_current_user
from app.core.errors import AppError

# Mock User
class MockUser:
    uid = "test_user_id"

def override_get_current_user():
    return MockUser()

@pytest.fixture(autouse=True)
def setup_dependencies():
    app.dependency_overrides[get_current_user] = override_get_current_user
    yield
    app.dependency_overrides.pop(get_current_user, None)

client = TestClient(app)

@patch("app.domains.media.routes.audio.get_db")
@patch("app.domains.media.services.prompt_gen_service.PromptGenService.theme_bgm_prompt")
def test_get_theme_bgm_prompt(mock_prompt, mock_db):
    # Mock firestore docs
    mock_client = MagicMock()
    mock_db.return_value = mock_client
    
    mock_pub = MagicMock()
    mock_pub.exists = True
    mock_pub.to_dict.return_value = {
        "author_uid": "test_user_id",
        "title": "Story Title",
        "synopsis": "Story Synopsis",
        "genre_i18n": {"ko": "로맨스"},
        "is_adult": False
    }
    mock_client.collection.return_value.document.return_value.get.side_effect = [mock_pub, MagicMock()]
    
    mock_prompt.return_value = {
        "title": "Romantic Melody",
        "genre": "Cinematic Romantic",
        "style": "acoustic, piano, slow",
        "mood": "loving, sweet",
        "song_structure": "Intro -> Verse -> Chorus -> Outro",
        "prompt": "A beautiful romantic acoustic guitar song with soft piano."
    }

    response = client.post(
        "/api/v1/audio/bgm/prompt/theme",
        json={"content_id": "content_123"}
    )
    
    assert response.status_code == 200
    assert response.json()["title"] == "Romantic Melody"


@patch("app.domains.media.routes.audio.get_db")
@patch("app.domains.media.services.prompt_gen_service.PromptGenService.character_bgm_prompt")
def test_get_character_bgm_prompt(mock_prompt, mock_db):
    mock_client = MagicMock()
    mock_db.return_value = mock_client
    
    mock_pub = MagicMock()
    mock_pub.exists = True
    mock_pub.to_dict.return_value = {
        "author_uid": "test_user_id",
        "is_adult": False
    }
    
    mock_priv = MagicMock()
    mock_priv.exists = True
    mock_priv.to_dict.return_value = {
        "characters": [
            {
                "character_id": "char_123",
                "static": {"name": "Hero"},
                "behavioral": {}
            }
        ]
    }
    mock_client.collection.return_value.document.return_value.get.side_effect = [mock_pub, mock_priv]
    
    mock_prompt.return_value = {
        "title": "Heroic Theme",
        "genre": "Orchestral",
        "style": "brass, cinematic",
        "mood": "epic",
        "song_structure": "Intro -> Verse -> Chorus",
        "prompt": "An epic orchestral BGM."
    }

    response = client.post(
        "/api/v1/audio/bgm/prompt/character",
        json={
            "content_id": "content_123",
            "character_id": "char_123",
            "emotion": "희"
        }
    )
    
    assert response.status_code == 200
    assert response.json()["title"] == "Heroic Theme"


@patch("app.domains.media.routes.audio.get_db")
@patch("app.domains.media.services.bgm_gen_service.BgmGenService.generate_bgm")
def test_generate_bgm_success(mock_gen, mock_db):
    mock_client = MagicMock()
    mock_db.return_value = mock_client
    
    mock_pub = MagicMock()
    mock_pub.exists = True
    mock_pub.to_dict.return_value = {"author_uid": "test_user_id"}
    mock_client.collection.return_value.document.return_value.get.return_value = mock_pub
    
    mock_gen.return_value = {
        "audio_url": "https://firebase.storage/some_audio.mp3",
        "gem_spent": 2,
        "gem_balance": 10
    }

    response = client.post(
        "/api/v1/audio/bgm/generate",
        json={
            "content_id": "content_123",
            "bgm_type": "theme",
            "prompt": "A beautiful song."
        }
    )
    
    assert response.status_code == 200
    assert response.json()["audio_url"] == "https://firebase.storage/some_audio.mp3"


@patch("app.domains.media.routes.audio.get_db")
@patch("app.domains.media.services.bgm_gen_service.BgmGenService.generate_bgm")
def test_generate_bgm_insufficient_gems(mock_gen, mock_db):
    mock_client = MagicMock()
    mock_db.return_value = mock_client
    
    mock_pub = MagicMock()
    mock_pub.exists = True
    mock_pub.to_dict.return_value = {"author_uid": "test_user_id"}
    mock_client.collection.return_value.document.return_value.get.return_value = mock_pub
    
    mock_gen.side_effect = AppError("INSUFFICIENT_GEM_BALANCE")

    response = client.post(
        "/api/v1/audio/bgm/generate",
        json={
            "content_id": "content_123",
            "bgm_type": "theme",
            "prompt": "A beautiful song."
        }
    )
    
    assert response.status_code == 402
    assert response.json()["detail"]["code"] == "INSUFFICIENT_GEM_BALANCE"

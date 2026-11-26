"""자체 모델(참조 이미지 없는 SDXL txt2img)용 프롬프트 — 참조 이미지 번호 대신 외모를 직접 쓰게 하고, 애니는 태그로."""
import asyncio
import json

from app.domains.media.services.prompt_gen_service import PromptGenService
from app.models.image import ImageStyle

CHARS = [{"name": "노에", "gender": "female", "hair": "black bob", "base_image_url": "gs://x/noe.png"}]


def _capture(monkeypatch, reply):
    seen = {}

    async def fake_call(self, system, user, max_tokens=512, is_adult=False):
        seen["system"], seen["user"] = system, json.loads(user)
        return reply

    monkeypatch.setattr(PromptGenService, "_call", fake_call)
    return seen


def test_cover_for_sdxl_drops_reference_indexes(monkeypatch):
    seen = _capture(monkeypatch, {"positive": "p"})
    asyncio.run(PromptGenService().cover_prompt("t", "s", CHARS, ImageStyle.REALISTIC, sdxl=True))
    assert "ref_index" not in seen["user"]["characters"][0]
    assert "NO reference images" in seen["system"] and "Danbooru" not in seen["system"]


def test_cover_without_sdxl_keeps_reference_indexes(monkeypatch):
    seen = _capture(monkeypatch, {"positive": "p"})
    asyncio.run(PromptGenService().cover_prompt("t", "s", CHARS, ImageStyle.REALISTIC))
    assert seen["user"]["characters"][0]["ref_index"] == 1
    assert "NO reference images" not in seen["system"]


def test_anime_scene_for_sdxl_asks_for_tags_and_no_reference_phrasing(monkeypatch):
    seen = _capture(monkeypatch, {"opening": "1girl, lab, night", "characters": ["1girl, black hair, bob cut"]})
    positive, _ = asyncio.run(PromptGenService().scene_prompt(
        {"situation": "late night in the lab"}, CHARS, ImageStyle.ANIME, sdxl=True))
    assert "Danbooru" in seen["system"] and "exactly ONE person" in seen["system"]
    assert "image" not in positive.split("\n\n", 1)[1]          # "Place the character from the first image" 없음


def test_sdxl_prompts_keep_only_the_first_character(monkeypatch):
    two = CHARS + [{"name": "하루", "gender": "female", "hair": "silver", "base_image_url": "gs://x/haru.png"}]
    seen = _capture(monkeypatch, {"positive": "p"})
    asyncio.run(PromptGenService().cover_prompt("t", "s", two, ImageStyle.REALISTIC, sdxl=True))
    assert [c["hair"] for c in seen["user"]["characters"]] == ["black bob"]
    assert "exactly one person" in seen["system"]
    seen = _capture(monkeypatch, {"opening": "o", "characters": ["c"]})
    asyncio.run(PromptGenService().scene_prompt({"situation": "s"}, two, ImageStyle.REALISTIC, sdxl=True))
    assert [c["hair"] for c in seen["user"]["characters"]] == ["black bob"]
    seen = _capture(monkeypatch, {"positive": "p"})
    asyncio.run(PromptGenService().cover_prompt("t", "s", two, ImageStyle.REALISTIC))
    assert len(seen["user"]["characters"]) == 2


def test_scene_character_given_as_fields_is_joined(monkeypatch):
    _capture(monkeypatch, {"opening": "cafe", "characters": [{"hair": "black bob", "outfit": "sweater"}]})
    positive, _ = asyncio.run(PromptGenService().scene_prompt({"situation": "s"}, CHARS, ImageStyle.REALISTIC, sdxl=True))
    assert positive.endswith("black bob, sweater.") and "{" not in positive


def test_sdxl_prompts_forbid_mixed_heritage_words(monkeypatch):
    seen = _capture(monkeypatch, {"positive": "p"})
    asyncio.run(PromptGenService().cover_prompt("t", "s", CHARS, ImageStyle.REALISTIC, sdxl=True))
    assert "Never write mixed-heritage" in seen["system"]
    seen = _capture(monkeypatch, {"opening": "o", "characters": ["c"]})
    positive, _ = asyncio.run(PromptGenService().scene_prompt({"situation": "s"}, CHARS, ImageStyle.ANIME, sdxl=True))
    assert "Never write mixed-heritage" in seen["system"] and "japanese" not in positive.lower()
    seen = _capture(monkeypatch, {"positive": "p"})
    asyncio.run(PromptGenService().cover_prompt("t", "s", CHARS, ImageStyle.REALISTIC))
    assert "Never write mixed-heritage" not in seen["system"]


def test_strip_nationality_keeps_appearance_and_outfit_names():
    from app.domains.media.services.image_gen_service import strip_nationality
    assert strip_nationality(
        "an adult half-Korean half-Russian woman, mixed Korean and Slavic facial features, silver hair") == \
        "an adult woman, silver hair"
    assert strip_nationality("an 18-year-old Japanese-French woman of Korean descent, black bob") == \
        "an 18-year-old woman, black bob"
    assert strip_nationality("1girl, solo, korean, french braid, japanese clothes, chinese dress") == \
        "1girl, solo, french braid, japanese clothes, chinese dress"


def test_real_anime_scene_uses_tags_and_its_own_style_lead(monkeypatch):
    seen = _capture(monkeypatch, {"opening": "cafe", "characters": ["1girl, black hair"]})
    positive, _ = asyncio.run(PromptGenService().scene_prompt({"situation": "s"}, CHARS, ImageStyle.REAL_ANIME, sdxl=True))
    assert "Danbooru" in seen["system"] and positive.startswith("2.5D art blending anime and realism.")


def test_strip_nationality_keeps_one_word_for_models_that_take_it():
    from app.domains.media.services.image_gen_service import strip_nationality
    assert strip_nationality("an adult half-Korean half-Russian woman, mixed Korean and Slavic facial features, silver hair",
                             keep_single=True) == "an adult Korean woman, silver hair"
    assert strip_nationality("an 18-year-old Japanese-French woman, black bob", keep_single=True) == \
        "an 18-year-old Japanese woman, black bob"
    assert strip_nationality("1girl, solo, korean, biracial, french braid", keep_single=True) == \
        "1girl, solo, korean, french braid"


def test_ledger_decides_nationality_per_checkpoint():
    from app.shared.self_model import keeps_nationality
    assert keeps_nationality("WillowbarkXL_V1.safetensors") and keeps_nationality("realcartoonXL_v6.safetensors")
    assert not keeps_nationality("yomama25DIllustrious_illustriousV20.safetensors")
    assert not keeps_nationality("animagine-xl-4.0-opt.safetensors") and not keeps_nationality(None)

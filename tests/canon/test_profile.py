"""인물 노트: 비중 있는 인물만, 줄거리 대신 기질·말투를 장면 프롬프트에 붙인다."""
import asyncio
import json

from app.domains.canon.assemble import assemble
from app.domains.canon.build import CanonBuilder
from app.domains.canon.profile import PROFILE_SYSTEM, build_profiles, load_profile, profile_text
from app.domains.canon.store import MemoryCanonStore
from tests.canon.test_canon import TEXT, FakeLlm, fake_embed

NOTE = {"temperament": "의리를 목숨처럼 여기고 오만하다", "speech": "낮고 무거운 하대, 스스로 '이 관모'",
        "lines": ["형님의 뜻이라면 따르겠소.", "물러서라."], "wants": "형님과의 맹세",
        "expression": "화가 나면 말수가 줄고 수염을 쓸어내린다", "limits": "맹세를 저버리지 않는다"}


class NoteLlm(FakeLlm):
    async def __call__(self, system, user, max_tokens):
        if system == PROFILE_SYSTEM:
            self.calls.append((system, user))
            return json.dumps(NOTE, ensure_ascii=False)
        return await super().__call__(system, user, max_tokens)


def _built():
    store, llm = MemoryCanonStore(), NoteLlm()
    result = asyncio.run(CanonBuilder(store, llm, fake_embed).build("c1", TEXT))
    return store, llm, result


def test_build_writes_notes_for_recurring_characters_only():
    store, llm, result = _built()
    cards = {c["name"]: c for c in store.tables["canon_characters"]}
    noted = {n for n, c in cards.items() if load_profile(c)}
    assert result["profiles"] == len(noted) > 0
    assert all(cards[n]["appearances"] >= 2 for n in noted)            # 단역은 노트 없음
    assert load_profile(cards["유비"])["speech"].startswith("낮고") and not load_profile(cards["관우"])
    user = next(u for s, u in llm.calls if s == PROFILE_SYSTEM and "유비" in u)
    assert "원작에서 한 일" in user


def test_scene_prompt_gets_note_only_for_people_in_the_scene():
    store, _, _ = _built()
    with_note = asyncio.run(assemble(store, "c1", 3, "유비가 말한다", names=["유비"], embed=fake_embed))
    assert "[인물 노트]" in with_note and "이 관모" in with_note
    without = asyncio.run(assemble(store, "c1", 3, "유비가 말한다", names=[], embed=fake_embed))
    assert "[인물 노트]" not in without


def test_one_failure_does_not_stop_the_rest():
    store, _, _ = _built()

    async def flaky(system, user, max_tokens):
        if "인물: 유비" in user:
            raise RuntimeError("model down")
        return json.dumps(NOTE, ensure_ascii=False)
    for c in store.tables["canon_characters"]:
        c["profile"] = None
    made = asyncio.run(build_profiles(store, "c1", flaky))
    cards = {c["name"]: c for c in store.tables["canon_characters"]}
    assert not load_profile(cards["유비"]) and load_profile(cards["장비"]) and made == 1


def test_profile_text_is_empty_without_note_and_tolerates_bad_json():
    assert profile_text({"profile": None}) == ""
    assert profile_text({"profile": "{broken"}) == ""
    assert "말투: 낮고" in profile_text({"profile": json.dumps(NOTE, ensure_ascii=False)})

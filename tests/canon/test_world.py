"""세계 노트와 장소: 앞부분만 보고 쓴 설정이 장면에, 영어 시대가 그림에 간다."""
import asyncio
import json

from app.domains.canon.assemble import assemble
from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import MemoryCanonStore
from app.domains.canon.world import WORLD_SYSTEM, build_world, places_up_to, world_text
from tests.canon.test_canon import TEXT, FakeLlm, fake_embed

WORLD = {"era": "후한 말 중국", "era_en": "late Eastern Han dynasty China", "land": "황하 이북의 들판",
         "society": "환관과 외척이 다툰다", "rules": "말과 수레로 다닌다", "speech": "주공·형님 같은 호칭",
         "tone": "장중한 연의체"}


class WorldLlm(FakeLlm):
    async def __call__(self, system, user, max_tokens):
        if system == WORLD_SYSTEM:
            self.calls.append((system, user))
            return json.dumps(WORLD, ensure_ascii=False)
        return await super().__call__(system, user, max_tokens)


def test_build_returns_world_note_from_the_opening():
    llm = WorldLlm()
    result = asyncio.run(CanonBuilder(MemoryCanonStore(), llm, fake_embed).build("c1", TEXT))
    assert result["world"]["era_en"] == "late Eastern Han dynasty China"
    user = next(u for s, u in llm.calls if s == WORLD_SYSTEM)
    assert "원작 첫머리" in user and "도원" in user                       # 자주 나온 장소도 본다
    assert "- 시대: 후한 말 중국" in world_text(result["world"]) and "era_en" not in world_text(result["world"])


def test_world_failure_is_an_empty_note():
    async def boom(*a):
        raise RuntimeError("down")
    assert asyncio.run(build_world("글", [], [], boom)) == {}


def test_places_count_only_up_to_pointer():
    events = [{"chapter_no": 1, "place": "도원"}, {"chapter_no": 1, "place": "도원"},
              {"chapter_no": 3, "place": "낙양"}, {"chapter_no": 2, "place": ""}]
    assert places_up_to(events, 2) == [("도원", 1)]


def test_scene_context_names_places_and_what_happened_here():
    store = MemoryCanonStore()
    asyncio.run(CanonBuilder(store, WorldLlm(), fake_embed).build("c1", TEXT))
    ctx = asyncio.run(assemble(store, "c1", 3, "술을 마신다", embed=fake_embed, place="도원"))
    assert "## 장소" in ctx and "주요 장소: 도원(1회~)" in ctx and "도원에서 있었던 일: [1회] 도원결의" in ctx


def test_image_era_comes_from_world_note(mocker):
    from app.domains.media.services.image_gen_service import ImageGenService
    svc = ImageGenService.__new__(ImageGenService)
    svc.db = mocker.Mock()
    svc.db.collection.return_value.document.return_value.get.return_value = mocker.Mock(
        exists=True, to_dict=lambda: {"canon": {"world": WORLD}})
    assert svc._get_era("c1") == "late Eastern Han dynasty China"

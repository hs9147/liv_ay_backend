import asyncio
import json

from app.domains.canon.assemble import assemble
from app.domains.canon.build import CanonBuilder, Registry, parse_json
from app.domains.canon.segment import split_chapters, split_chunks, estimate_tokens
from app.domains.canon.store import MemoryCanonStore

# 삼국지연의(공유 저작물) 앞부분을 흉내 낸 짧은 원문
TEXT = (
    "第一回 宴桃園豪傑三結義\n劉備字玄德。張飛字翼德。關羽字雲長。三人於桃園結為兄弟。\n"
    "第二回 張翼德怒鞭督郵\n玄德為安喜縣尉。督郵索賄，翼德怒而鞭之。\n"
    "第三回 議溫明董卓叱丁原\n董卓入京，欲廢少帝。丁原不從，呂布殺丁原。\n"
)

# 회마다 LLM이 돌려줄 추출 결과(가짜)
EXTRACT = {
    1: {"summary": "유비·관우·장비가 도원에서 의형제를 맺는다.",
        "characters": [{"name": "유비", "aliases": ["현덕"], "faction": "의용군", "description": "한 황실의 후예",
                        "role": "의형제를 맺음"},
                       {"name": "관우", "aliases": ["운장"], "faction": "의용군", "description": "붉은 얼굴의 장수",
                        "role": "의형제를 맺음"},
                       {"name": "장비", "aliases": ["익덕"], "faction": "의용군", "description": "성급한 장수",
                        "role": "의형제를 맺음"}],
        "events": [{"summary": "도원결의", "characters": ["유비", "관우", "장비"], "place": "도원"}]},
    2: {"summary": "장비가 뇌물을 요구한 독우를 매질한다.",
        "characters": [{"name": "익덕", "aliases": [], "role": "독우를 매질함"},
                       {"name": "현덕", "aliases": [], "role": "안희현 현위가 됨"},
                       {"name": "독우", "aliases": [], "description": "뇌물을 밝히는 관리", "role": "뇌물을 요구함"}],
        "events": [{"summary": "장비가 독우를 매질", "characters": ["익덕", "독우"], "place": "안희현"}]},
    3: {"summary": "동탁이 입경하고 여포가 정원을 죽인다.",
        "characters": [{"name": "동탁", "aliases": ["중영"], "faction": "서량", "description": "야심가",
                        "role": "황제를 폐하려 함"},
                       {"name": "정원", "aliases": [], "faction": "병주", "description": "병주 자사",
                        "role": "동탁에 반대하다 죽음", "died": True},
                       {"name": "여포", "aliases": ["봉선"], "faction": "병주", "description": "정원의 양자",
                        "role": "정원을 죽임"}],
        "events": [{"summary": "여포가 정원을 죽인다", "characters": ["여포", "정원"], "place": "낙양"}]},
}


class FakeLlm:
    def __init__(self):
        self.calls = []

    async def __call__(self, system, user, max_tokens):
        self.calls.append((system, user))
        for no in (3, 2, 1):
            if f"第{'一二三'[no - 1]}回" in user:
                return "```json\n" + json.dumps(EXTRACT[no], ensure_ascii=False) + "\n```"
        return json.dumps({"summary": "요약: " + user[:20]}, ensure_ascii=False)


async def fake_embed(texts):
    # '관우'·'운장'이 나오면 1번 축, 아니면 2번 축 — 검색이 장면과 맞는 조각을 고르는지 본다
    return [[1.0, 0.0] if ("關羽" in t or "관우" in t or "董卓" in t or "동탁" in t) else [0.0, 1.0] for t in texts]


def _build(max_chapters=None, arc_size=10):
    store, llm = MemoryCanonStore(), FakeLlm()
    result = asyncio.run(CanonBuilder(store, llm, fake_embed, arc_size=arc_size).build("c1", TEXT, max_chapters))
    return store, llm, result


def test_split_chapters_by_headings_and_fixed_sections():
    chs = split_chapters(TEXT)
    assert [c.no for c in chs] == [1, 2, 3]
    assert chs[0].title.startswith("第一回") and TEXT[chs[1].start:].startswith("第二回")
    assert chs[-1].end == len(TEXT)
    plain = ("문단입니다.\n" * 3000)
    secs = split_chapters(plain)
    assert len(secs) > 1 and secs[0].title == "§1" and secs[-1].end == len(plain)
    assert all(plain[s.end - 1] == "\n" for s in secs[:-1])
    assert split_chapters("제 1 회 시작\n본문\n제2회 다음\n본문")[1].title == "제2회 다음"


def test_split_chunks_overlap_and_token_estimate():
    chunks = split_chunks("가" * 3000, size=1500, overlap=200)
    assert [len(c) for c in chunks] == [1500, 1500, 400]
    assert split_chunks("   ") == []
    assert estimate_tokens("관우") == 2 and estimate_tokens("abcd") == 1


def test_registry_merges_aliases_and_keeps_first_intro():
    reg = Registry()
    a = reg.add(1, {"name": "유비", "aliases": ["현덕"], "description": "황실의 후예", "faction": "의용군"})
    b = reg.add(5, {"name": "현덕", "description": "서주목", "faction": "서주"})
    assert a == b and reg.people[a].description == "황실의 후예" and reg.people[a].last_chapter == 5
    assert reg.people[a].appearances == 2


def test_build_writes_everything_and_resolves_names_across_chapters():
    store, llm, result = _build()
    assert result["chapters"] == 3 and result["failed_chapters"] == [] and result["overview"]
    chars = {c["name"]: c for c in store.tables["canon_characters"]}
    assert set(chars) == {"유비", "관우", "장비", "독우", "동탁", "정원", "여포"}
    assert chars["장비"]["appearances"] == 2 and chars["장비"]["first_chapter"] == 1
    assert chars["정원"]["death_chapter"] == 3
    # 2회 사건의 '익덕'은 대표 이름 '장비'로 저장된다
    ev2 = [e for e in store.tables["canon_events"] if e["chapter_no"] == 2][0]
    assert ev2["characters"] == ["장비", "독우"]
    # 2회 추출에는 1회까지의 인물 명단이 같이 간다
    assert "유비(현덕)" in llm.calls[1][1]
    assert len(store.tables["canon_chunks"]) == 3 and len(store.tables["canon_arcs"]) == 1


def test_rebuild_replaces_old_rows():
    store, llm = MemoryCanonStore(), FakeLlm()
    builder = CanonBuilder(store, llm, fake_embed)
    asyncio.run(builder.build("c1", TEXT))
    asyncio.run(builder.build("c1", TEXT, max_chapters=1))
    assert {c["chapter_no"] for c in store.tables["canon_chapters"]} == {1}
    assert len(store.tables["canon_characters"]) == 3


def test_bad_json_is_retried_then_recorded_as_failed():
    store = MemoryCanonStore()

    async def broken(system, user, max_tokens):
        return "not json" if "回" in user else '{"summary": "x"}'
    result = asyncio.run(CanonBuilder(store, broken, fake_embed).build("c1", TEXT, max_chapters=2))
    assert result["failed_chapters"] == [1, 2]
    assert len(store.tables["canon_chapters"]) == 2


def test_assemble_respects_pointer_and_picks_scene_people():
    store, _, _ = _build(arc_size=2)
    ctx = asyncio.run(assemble(store, "c1", pointer=2, scene_text="운장이 칼을 들었다", names=["유비"],
                               embed=fake_embed))
    assert "## 등장인물" in ctx and "관우 (운장)" in ctx and "유비 (현덕)" in ctx
    # 3회(시점 뒤)의 요약·사건·원문·인물은 나오지 않는다
    assert "동탁" not in ctx and "董卓" not in ctx and "여포" not in ctx
    assert "## 원작 발췌" in ctx and "關羽" in ctx


def test_assemble_story_layer_uses_only_finished_arcs_and_death_shows_after():
    store, _, _ = _build(arc_size=2)
    ctx = asyncio.run(assemble(store, "c1", pointer=3, scene_text="정원과 여포", embed=fake_embed))
    assert "## 지금까지의 줄거리" in ctx and "[1~2회]" in ctx
    assert "3회에서 죽음" in ctx


def test_assemble_budget_and_empty_library():
    store, _, _ = _build()
    small = asyncio.run(assemble(store, "c1", pointer=3, scene_text="동탁", budget=60, embed=fake_embed))
    assert estimate_tokens(small) <= 60 + 40   # 제목 줄 몫만큼만 넘는다
    assert asyncio.run(assemble(MemoryCanonStore(), "none", 5, "x", embed=fake_embed)) == ""


def test_parse_json_strips_fences():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('설명\n{"a": 2}') == {"a": 2}


def test_migrate_legacy_copies_only_context(mocker):
    from app.domains.canon import migrate_legacy as m
    mocker.patch.object(m, "download_context", side_effect=lambda url: "GCS 원문" if url else "")

    def doc(id_, data):
        d = mocker.Mock(id=id_)
        d.to_dict.return_value = data
        return d
    docs = [doc("a", {"context_storage_url": "gs://b/a.txt", "characters": [{"name": "옛 인물"}]}),
            doc("b", {"context": "문서 안 원문", "events": [1]}),
            doc("c", {"characters": [{"name": "원문 없음"}]}),
            doc("d", {"context": "x", "canon": {"source_url": "gs://b/canon/d/source.txt"}})]
    db = mocker.Mock()
    db.collection.return_value.stream.return_value = docs
    uploaded = {}

    def upload(cid, text):
        uploaded[cid] = text
        return f"gs://b/canon/{cid}/source.txt"

    preview = m.migrate(db, upload, apply=False)
    assert [r["action"] for r in preview] == ["copy", "copy", "skip", "skip"] and uploaded == {}
    m.migrate(db, upload, apply=True)
    assert uploaded == {"a": "GCS 원문", "b": "문서 안 원문"}
    docs[0].reference.set.assert_called_once_with(
        {"canon": {"source_url": "gs://b/canon/a/source.txt", "status": "source_only"}}, merge=True)

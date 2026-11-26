import asyncio
import json

import pytest

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import MemoryCanonStore
from app.domains.play import engine as eng
from app.domains.play.engine import PlayEngine
from app.domains.play.models import PlayStartRequest, PlayTurnRequest
from app.domains.play.repo import MemorySessionRepo
from tests.canon.test_canon import TEXT, FakeLlm, fake_embed


def _library():
    store = MemoryCanonStore()
    asyncio.run(CanonBuilder(store, FakeLlm(), fake_embed).build("c1", TEXT))
    return store


def scene(**kw):
    base = {"narration": "도원에 복숭아꽃이 흩날린다.", "dialogue": [{"speaker": "운장", "text": "형님.", "emotion": "joy"}],
            "choices": ["술을 따른다", "칼을 뽑는다", "떠난다"], "chapter": 1, "facts": [],
            "changes": [], "present": ["관우"]}
    base.update(kw)
    return base


class ScriptedLlm:
    """장면 JSON을 차례로 돌려준다. 받은 프롬프트를 남긴다."""

    def __init__(self, *scenes):
        self.scenes, self.prompts = list(scenes), []

    async def __call__(self, system, user, max_tokens, is_adult=False):
        self.prompts.append(user)
        self.adult_flags = getattr(self, "adult_flags", []) + [is_adult]
        s = self.scenes.pop(0)
        return s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)


class Ledger:
    def __init__(self):
        self.rows = []

    def __call__(self, uid, amount, tx, content_id):
        self.rows.append((uid, amount, tx))
        return {"ok": True}


def make(llm, status="ready", chapters=3, is_adult=False, allowed=True, unfiltered=None):
    ledger = Ledger()

    async def moderate(uid, text, cid):
        return allowed
    e = PlayEngine(_library(), MemorySessionRepo(),
                   lambda cid: {"canon": {"status": status, "chapters": chapters}, "is_adult": is_adult},
                   llm=llm, embed=fake_embed, charge=ledger, moderate=moderate, check_limit=lambda uid: None, unfiltered=unfiltered)
    return e, ledger


def start(e, **kw):
    return asyncio.run(e.start("u1", PlayStartRequest(content_id="c1", **kw)))


def test_start_requires_ready_library():
    e, _ = make(ScriptedLlm(scene()), status="source_only")
    with pytest.raises(AppError) as ex:
        start(e)
    assert ex.value.code == "CANON_NOT_READY"


def test_start_as_canon_character_resolves_aliases_and_reports_new_people():
    e, ledger = make(ScriptedLlm(scene()))
    chars = asyncio.run(e.characters("c1"))
    liu = next(c for c in chars if c["name"] == "유비")
    r = start(e, protagonist_id=liu["character_id"])
    assert r["turn"] == 1 and r["pointer"] == 1 and ledger.rows == []          # 시작은 과금 없음
    assert r["scene"]["dialogue"][0]["character_id"] is not None               # '운장' → 관우
    assert [p["name"] for p in r["present"]] == ["관우"]
    assert [p["name"] for p in r["new_characters"]] == ["관우"]
    assert r["present"][0]["favor"] == 50


def test_protagonist_is_never_present_or_tracked():
    e, _ = make(ScriptedLlm(scene(present=["유비", "관우"], changes=[{"character": "유비", "joy": 10}])))
    liu = next(c for c in asyncio.run(e.characters("c1")) if c["name"] == "유비")
    r = start(e, protagonist_id=liu["character_id"])
    assert [p["name"] for p in r["present"]] == ["관우"]
    s = e.repo.get(r["session_id"])
    assert liu["character_id"] not in s["states"]


def test_turn_costs_and_refund_on_failure():
    e, ledger = make(ScriptedLlm(scene(), scene(), scene(), "broken", "broken"))
    sid = start(e, protagonist_name="떠돌이")["session_id"]
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, text="관우에게 말을 건다")))
    with pytest.raises(AppError):
        asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=1)))
    assert ledger.rows == [("u1", -3, "text"), ("u1", -10, "custom_text"),
                           ("u1", -3, "text"), ("u1", 3, "text_refund")]


def test_turn_validation_owner_choice_moderation():
    e, ledger = make(ScriptedLlm(scene()), allowed=False)
    sid = start(e)["session_id"]
    with pytest.raises(AppPermissionError):
        asyncio.run(e.turn("other", PlayTurnRequest(session_id=sid, choice=0)))
    with pytest.raises(AppError) as ex:
        asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=7)))
    assert ex.value.code == "INVALID_CHOICE"
    with pytest.raises(AppError) as ex:
        asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, text="나쁜 말")))
    assert ex.value.code == "INPUT_BLOCKED" and ledger.rows == []
    with pytest.raises(ValueError):
        PlayTurnRequest(session_id=sid, choice=0, text="둘 다")


def test_pointer_only_forward_step_capped_and_within_chapters():
    e, _ = make(ScriptedLlm(scene(chapter=1), scene(chapter=9), scene(chapter=1)), chapters=3)
    sid = start(e)["session_id"]
    assert asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))["pointer"] == 3
    assert asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))["pointer"] == 3
    e2, _ = make(ScriptedLlm(scene(chapter=1), scene(chapter=9)), chapters=20)
    sid2 = start(e2)["session_id"]
    assert asyncio.run(e2.turn("u1", PlayTurnRequest(session_id=sid2, choice=0)))["pointer"] == 4


def test_facts_lead_the_prompt_and_states_clamp():
    e, _ = make(ScriptedLlm(
        scene(facts=["관우가 조조 진영으로 갔다"], changes=[{"character": "관우", "favor": 90, "fear": -90}]),
        scene()))
    sid = start(e)["session_id"]
    r = asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    assert "# 판의 사실 (원작보다 우선)\n- 관우가 조조 진영으로 갔다" in e.llm.prompts[1]
    guan = r["present"][0]
    assert guan["favor"] == 70 and guan["fear"] == 30     # 한 턴 ±20 제한, 0~100
    assert r["new_characters"] == []                      # 이미 본 사람


def test_facts_capped_at_100():
    e, _ = make(ScriptedLlm(scene(facts=[f"사실{i}" for i in range(150)])))
    sid = start(e)["session_id"]
    facts = e.repo.get(sid)["facts"]
    assert len(facts) == 100 and facts[0] == "사실50"


def test_canon_context_stops_at_pointer():
    e, _ = make(ScriptedLlm(scene(chapter=1)))
    start(e, start_chapter=2)
    prompt = e.llm.prompts[0]
    assert "원작 2회 시점" in prompt and "동탁" not in prompt and "董卓" not in prompt


def test_self_model_uses_smaller_budget(monkeypatch):
    seen = {}

    async def fake_assemble(store, cid, pointer, scene_text="", names=None, budget=0, embed=None, place=""):
        seen["budget"] = budget
        return ""
    monkeypatch.setattr(eng, "assemble", fake_assemble)
    monkeypatch.setattr("app.shared.self_model.self_model_requested", lambda: True)
    e, _ = make(ScriptedLlm(scene()))
    start(e)
    assert seen["budget"] == eng.SELF_MODEL_BUDGET


def test_sessions_list_get_delete():
    e, _ = make(ScriptedLlm(scene()))
    sid = start(e)["session_id"]
    assert [s["session_id"] for s in e.list_sessions("u1")] == [sid]
    assert e.get_session("u1", sid)["last_scene"]["choices"][0] == "술을 따른다"
    with pytest.raises(AppPermissionError):
        e.delete_session("x", sid)
    e.delete_session("u1", sid)
    assert e.list_sessions("u1") == []


def test_routes_map_errors(mocker):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.core.dependencies import AuthenticatedUser, get_current_user
    from app.domains.play import routes

    e, _ = make(ScriptedLlm(scene()), status="building")
    mocker.patch.object(routes, "get_engine", return_value=e)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(uid="u1", email=None)
    c = TestClient(app)
    r = c.post("/api/v1/play/start", json={"content_id": "c1"})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "CANON_NOT_READY"
    assert c.get("/api/v1/play/sessions/none").status_code == 404
    assert c.get("/api/v1/play/sessions").json() == {"sessions": []}


# ── 함께하기 ──────────────────────────────────────────────

from app.domains.play.models import PlayJoinRequest  # noqa: E402


def test_join_turns_and_prompt_lists_party():
    e, ledger = make(ScriptedLlm(scene(), scene(present=["관우", "장비"])))
    chars = asyncio.run(e.characters("c1"))
    zhang = next(c for c in chars if c["name"] == "장비")
    sid = start(e, protagonist_name="떠돌이", max_players=2)["session_id"]
    view = asyncio.run(e.join("u2", sid, PlayJoinRequest(protagonist_id=zhang["character_id"])))
    assert [p["name"] for p in view["players"]] == ["떠돌이", "장비"] and view["protagonist"]["name"] == "장비"
    r = asyncio.run(e.turn("u2", PlayTurnRequest(session_id=sid, choice=0)))
    assert "# 주인공 일행 (함께 플레이)" in e.llm.prompts[1] and "장비: 술을 따른다" in e.llm.prompts[1]
    assert [p["name"] for p in r["present"]] == ["관우"]          # 플레이어 인물(장비)은 빠진다
    assert ledger.rows == [("u2", -3, "text")]                  # 낸 사람이 낸다
    assert {s["session_id"] for s in e.list_sessions("u2")} == {sid}


def test_join_full_taken_and_member_leave():
    e, _ = make(ScriptedLlm(scene()))
    sid = start(e, protagonist_name="떠돌이", max_players=2)["session_id"]
    with pytest.raises(AppError) as ex:
        asyncio.run(e.join("u2", sid, PlayJoinRequest(protagonist_name="떠돌이")))
    assert ex.value.code == "PROTAGONIST_TAKEN"
    asyncio.run(e.join("u2", sid, PlayJoinRequest(protagonist_name="나그네")))
    with pytest.raises(AppError) as ex:
        asyncio.run(e.join("u3", sid, PlayJoinRequest()))
    assert ex.value.code == "SESSION_FULL"
    e.delete_session("u2", sid)                                   # 나가기
    assert e.repo.get(sid)["members"] == ["u1"]
    e.delete_session("u1", sid)                                   # 방장이 지우기
    assert e.repo.get(sid) is None


def test_simultaneous_turns_keep_first_and_refund_second():
    e, ledger = make(ScriptedLlm(scene(), scene(), scene()))
    sid = start(e, max_players=2)["session_id"]
    asyncio.run(e.join("u2", sid, PlayJoinRequest(protagonist_name="나그네")))
    real_save = e.repo.save_if

    def racing_save(session_id, data, expected):
        # 이 저장 직전에 다른 사람이 먼저 턴을 저장했다
        e.repo.sessions[session_id]["turn"] = expected + 1
        e.repo.save_if = real_save
        return real_save(session_id, data, expected)
    e.repo.save_if = racing_save
    with pytest.raises(AppError) as ex:
        asyncio.run(e.turn("u2", PlayTurnRequest(session_id=sid, choice=0)))
    assert ex.value.code == "TURN_CONFLICT"
    assert ledger.rows == [("u2", -3, "text"), ("u2", 3, "text_refund")]


# ── NSFW 필터를 해제한 사람에게는 모델 안전 설정도 풀린다 ─────────────────
def test_model_safety_stays_on_by_default():
    llm = ScriptedLlm(scene())
    start(make(llm)[0])
    assert llm.adult_flags == [False]


def test_adult_content_relaxes_model_safety():
    llm = ScriptedLlm(scene())
    start(make(llm, is_adult=True)[0])
    assert llm.adult_flags == [True]


def test_unfiltered_player_relaxes_model_safety():
    llm = ScriptedLlm(scene())
    start(make(llm, unfiltered=lambda uid: uid == "u1")[0])
    assert llm.adult_flags == [True]


def test_one_filtered_member_keeps_safety_for_the_whole_table():
    llm = ScriptedLlm(scene(), scene())
    e, _ = make(llm, unfiltered=lambda uid: uid == "u1")
    sid = start(e, max_players=2)["session_id"]
    e.repo.sessions[sid]["members"].append("u2")     # 필터를 켠 사람이 같은 판에 있다
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    assert llm.adult_flags == [True, False]


# ── 인물의 기억과 기분 회복 ───────────────────────────────────────
def test_memories_are_kept_and_shown_to_the_next_scene():
    first = scene(memories=[{"character": "운장", "kind": "promise", "note": "주인공이 술을 함께 마시기로 약속했다"},
                            {"character": "관우", "kind": "weird", "note": "이상한 종류는 정으로 둔다"}])
    llm = ScriptedLlm(first, scene())
    e, _ = make(llm)
    sid = start(e, protagonist_name="떠돌이")["session_id"]
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    mem = next(iter(e.repo.get(sid)["memories"].values()))
    assert [m["kind"] for m in mem] == ["promise", "bond"]
    assert "인물의 기억" in llm.prompts[1] and "술을 함께 마시기로" in llm.prompts[1]


def test_mood_settles_but_feelings_toward_hero_stay():
    angry = scene(changes=[{"character": "관우", "anger": 20, "favor": 20}])
    e, _ = make(ScriptedLlm(angry, scene(), scene()))
    sid = start(e, protagonist_name="떠돌이")["session_id"]
    st = lambda: next(iter(e.repo.get(sid)["states"].values()))
    assert st()["anger"] == 70 and st()["favor"] == 70
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    assert st()["anger"] < 70 and st()["favor"] == 70


# ── 세계·장소·때 ───────────────────────────────────────────────
def test_world_place_and_time_carry_into_the_next_scene():
    llm = ScriptedLlm(scene(place="도원", time="봄 저녁, 꽃비"), scene(place="", time=""))
    e, _ = make(llm)
    e.meta = lambda cid: {"canon": {"status": "ready", "chapters": 3,
                                    "world": {"era": "후한 말", "speech": "주공·형님"}}, "is_adult": False}
    r = start(e, protagonist_name="떠돌이")
    assert r["scene"]["place"] == "도원" and r["scene"]["time"] == "봄 저녁, 꽃비"
    assert "# 세계\n- 시대: 후한 말" in llm.prompts[0]
    r2 = asyncio.run(e.turn("u1", PlayTurnRequest(session_id=r["session_id"], choice=0)))
    assert "# 지금 장소와 때\n도원 / 봄 저녁, 꽃비" in llm.prompts[1]
    assert r2["scene"]["place"] == "도원"                                 # 비우면 그대로 이어진다


def test_old_session_gets_world_note_once():
    llm = ScriptedLlm(scene(), scene())
    e, _ = make(llm)
    sid = start(e, protagonist_name="떠돌이")["session_id"]
    e.repo.sessions[sid].pop("world")                                     # 세계 노트 전에 시작한 판
    e.meta = lambda cid: {"canon": {"status": "ready", "chapters": 3, "world": {"era": "후한 말"}}}
    asyncio.run(e.turn("u1", PlayTurnRequest(session_id=sid, choice=0)))
    assert "시대: 후한 말" in llm.prompts[1] and e.repo.get(sid)["world"]

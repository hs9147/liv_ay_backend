"""룰북 → 정의. **되먹임 고리와 판정**을 본다.

모델을 부르지 않는다 — 확인하려는 것은 "LLM이 똑똑한가"가 아니라 **틀린 것이 통과하지
못하는가**다. 그건 가짜 모델로 더 정확히 볼 수 있다.
"""
import json

import pytest

from app.domains.studio.services.boardgame_import_service import (
    MAX_ATTEMPTS,
    coverage_faults,
    BoardgameImportService,
    allowed_vocabulary,
    parse_definition,
    retry_message,
    system_prompt,
)

RULEBOOK = "세 칸을 먼저 이으면 이긴다는 아주 단순한 놀이다."

GOOD = {
    "schemaVersion": "1.0.0",
    "id": "x",
    "metadata": {
        "name": {"ko": "예시"},
        "coverage": [{"from": RULEBOOK, "to": "winConditions[0]"}],
    },
    "board": {"type": "squareGrid", "width": 3, "height": 3},
    "players": ["X", "O"],
    "turn": {"order": ["X", "O"], "mode": "sequential"},
    "pieces": [{"id": "x1", "owner": "X"}],
    "moves": [{"id": "place", "rule": "place"}],
    "winConditions": [
        {"primitive": "lineOfN", "subject": "lastMoved", "outcome": "subjectWins",
         "params": {"n": 3}}
    ],
}


class _Fake:
    """정해진 답을 차례로 내놓는 모델. 부른 메시지를 남긴다."""

    def __init__(self, *replies: str):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.systems: list[str] = []

    async def generate_json(self, system_prompt, user_message, max_output_tokens=0):
        # 시스템 지시와 사용자 메시지를 **따로** 받는지도 여기서 지켜진다.
        self.systems.append(system_prompt)
        self.prompts.append(user_message)
        return (self.replies.pop(0) if self.replies else "{}"), 0.0


def test_어휘는_스키마에서_온다():
    """손으로 적은 목록이면 계약이 늘어도 프롬프트가 따라가지 않는다."""
    v = allowed_vocabulary()
    assert "place" in v["rules"] and "step" in v["rules"]
    assert "lineOfN" in v["primitives"]
    assert set(v["outcomes"]) == {"activeLoses", "subjectWins", "draw", "mostPointsWins"}
    # 프롬프트가 그 목록을 실제로 싣는지 — 안 실으면 모델이 지어낸다.
    prompt = system_prompt()
    for value in v["primitives"]:
        assert value in prompt


def test_보드_토폴로지가_프롬프트에_실린다():
    """빼먹었더니 모델이 그래프 보드를 만나 **"스키마가 지원하지 않는다"**며 보드를
    통째로 버렸다. 스키마에는 nodeGraph가 있는데도 그랬다."""
    from app.domains.studio.services.boardgame_import_service import board_topologies

    names = board_topologies()
    assert any(n.startswith("nodeGraph") for n in names)
    assert any(n.startswith("squareGrid") for n in names)
    prompt = system_prompt()
    for n in names:
        assert n in prompt


def test_예시가_어휘_전체를_덮는다():
    """**룰북은 어느 축이든 들고 온다.** 프롬프트가 보여 주지 않은 축은 모델에게
    없는 것이고, 실측에서 매번 있는 예시를 베꼈다 — 카드 게임 룰북에 3×3 틱택토가,
    투표 게임에 1×1 보드가 나왔다.

    그래서 예시는 손으로 고르지 않고 `sync_contract.py`가 **어휘 전체를 덮도록**
    계산한다. 여기서는 그 결과가 실제로 덮는지 본다."""
    from app.domains.studio.contract import worked_examples

    examples = worked_examples()
    prompt = system_prompt()
    vocab = allowed_vocabulary()

    # 허용 어휘로 적어 둔 것은 예시에서 적어도 한 번 쓰이는 모습이 보여야 한다.
    used_rules = {m.get("rule") for ex in examples for m in (ex.get("moves") or [])}
    missing = [r for r in vocab["rules"] if r not in used_rules]
    assert not missing, f"예시에서 한 번도 쓰이지 않는 rule: {missing}"

    # `objectives`도 함께 본다. `majority`·`setCollection`은 winConditions enum에
    # 있지만 어떤 픽스처도 거기서 쓰지 않고 점수 목표로만 쓴다 — 모델이 봐야 하는
    # 것은 "그 프리미티브가 어떻게 생겼는가"이지 어느 필드에 놓였는가가 아니다.
    used_wins = set()
    for ex in examples:
        for w in ex.get("winConditions") or []:
            used_wins.add(w.get("primitive"))
            used_wins.update(o.get("primitive") for o in (w.get("of") or []))
        for o in ex.get("objectives") or []:
            used_wins.add(o.get("primitive"))
    missing = [p for p in vocab["primitives"] if p not in used_wins]
    assert not missing, f"예시에서 한 번도 쓰이지 않는 primitive: {missing}"

    # 보드 토폴로지 셋과 "보드 없는 게임"(카드·투표)이 모두 있어야 한다.
    kinds = {(ex.get("board") or {}).get("type") for ex in examples}
    for t in ("squareGrid", "nodeGraph", "hex", None):
        assert t in kinds, f"보드 유형 예시 없음: {t}"

    # 축을 드러내는 키들도 마찬가지.
    has = lambda key: any(key in ex for ex in examples)
    for key in ("cards", "playerRoles", "resourceTypes", "actionDice", "diceSetup",
                "objectives", "phases", "handVisibility", "kindVisibility"):
        assert has(key), f"축 예시 없음: {key}"

    assert '"tic-tac-toe"' in prompt


def test_완성된_예시가_프롬프트에_실린다():
    """최상위 키 이름만 주면 모델은 구조를 알아내지 못한다 — 실측에서 `turn`을
    `{"order": "clockwise"}`로, pieces를 `{"type","player"}`로 냈다."""
    prompt = system_prompt()
    assert '"tic-tac-toe"' in prompt, "예시가 벤더링되지 않았거나 실리지 않았다"
    # 예시가 답을 미리 주면 안 된다 — 검증에 쓰는 룰북의 게임은 예시에서 뺀다.
    assert "well-gonu" not in prompt and "우물고누" not in prompt


def test_울타리를_벗긴다():
    assert parse_definition('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_definition('{"a": 1}') == {"a": 1}


@pytest.mark.asyncio
async def test_한_번에_맞으면_되먹이지_않는다():
    fake = _Fake(json.dumps(GOOD))
    result = await BoardgameImportService(fake).from_rulebook(RULEBOOK)
    assert result["faults"] == []
    assert result["attempts"] == 1
    assert len(fake.prompts) == 1


@pytest.mark.asyncio
async def test_결함을_경로째_되먹이고_고쳐지면_통과한다():
    broken = dict(GOOD)
    broken["players"] = "X"  # 배열이어야 한다
    fake = _Fake(json.dumps(broken), json.dumps(GOOD))
    result = await BoardgameImportService(fake).from_rulebook(RULEBOOK)

    assert result["faults"] == []
    assert result["attempts"] == 2
    # 두 번째 프롬프트가 **어느 자리가 틀렸는지**를 담아야 모델이 고칠 수 있다.
    assert "/players" in fake.prompts[1]


@pytest.mark.asyncio
async def test_끝까지_안_고쳐지면_결함을_들고_돌아온다():
    broken = json.dumps({"id": "x"})
    fake = _Fake(broken, broken, broken)
    result = await BoardgameImportService(fake).from_rulebook(RULEBOOK)

    # 조용히 성공으로 만들지 않는다 — 통과하지 못한 것은 통과하지 못한 것이다.
    assert result["faults"]
    assert result["attempts"] == MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_JSON이_아니면_그것도_되먹인다():
    fake = _Fake("여기 정의를 만들었습니다:", json.dumps(GOOD))
    result = await BoardgameImportService(fake).from_rulebook(RULEBOOK)

    assert result["faults"] == []
    assert "not valid JSON" in fake.prompts[1]


@pytest.mark.asyncio
async def test_표현할_수_없다고_말한_것을_숨기지_않는다():
    """못 옮긴 규칙을 조용히 빠뜨리면 작가는 자기 게임이 줄어든 것을 모른다."""
    said = dict(GOOD)
    said["metadata"] = {**GOOD["metadata"], "unsupported": ["경매는 이 어휘로 못 옮긴다"]}
    result = await BoardgameImportService(_Fake(json.dumps(said))).from_rulebook(RULEBOOK)

    assert result["unsupported"] == ["경매는 이 어휘로 못 옮긴다"]


@pytest.mark.asyncio
async def test_지시는_시스템_자리로_간다():
    """사용자 메시지에 합쳐 넣으면 모델이 지시를 자료의 일부로 읽는다 — 첫 실측에서
    실제로 그랬다(룰북에 없는 규칙을 지어내고 승리 조건을 비웠다)."""
    fake = _Fake(json.dumps(GOOD))
    await BoardgameImportService(fake).from_rulebook(RULEBOOK)

    assert "lineOfN" in fake.systems[0], "어휘 목록이 시스템 자리에 없다"
    assert RULEBOOK in fake.prompts[0]
    assert RULEBOOK not in fake.systems[0], "룰북이 시스템 자리에 섞였다"


def test_되먹임_문구는_경로와_사유를_함께_준다():
    msg = retry_message([{"path": "/moves/0/rule", "message": "'jump' is not one of [...]"}])
    assert "/moves/0/rule" in msg and "not one of" in msg


def test_되먹임이_축소를_막는다():
    """실측에서 되먹임을 받은 모델이 결함을 없애는 가장 쉬운 길을 택했다 — 보드와
    규칙을 통째로 버리고 최소 정의를 냈다(`id: "minimal-game-fixed"`). 결함 0건이
    되었고 게임은 사라졌다. **스키마는 그것을 잡지 못한다** — 유효하지만 다른
    게임이기 때문이다."""
    msg = retry_message([{"path": "/moves", "message": "[] should be non-empty"}])
    lowered = msg.lower()
    assert "do not delete" in lowered
    assert "unsupported" in lowered, "못 옮길 때 갈 자리를 알려 주지 않으면 그냥 버린다"


# ── 커버리지: 스키마가 못 보는 누락 ──────────────────────────────

def test_반영되지_않은_줄을_지목한다():
    """실측에서 카드 게임은 "값만큼 치르고 카드를 산다"를, 경주는 "나온 눈만큼
    옮긴다"를 통째로 빠뜨렸고 **둘 다 결함 0건이었다.** 형식은 완전하고 규칙만 없었다."""
    rulebook = "보드: 다섯 자리가 선으로 이어져 있다.\n상대가 옮길 수 없으면 그 사람이 진다."
    definition = {"board": {}, "metadata": {"coverage": [
        {"from": "보드: 다섯 자리가 선으로 이어져 있다.", "to": "board"}]}}

    faults = coverage_faults(definition, rulebook)
    assert len(faults) == 1
    assert "상대가 옮길 수 없으면" in faults[0]["message"]


def test_없는_자리를_가리키면_반영되지_않은_것이다():
    """매핑을 형식적으로만 채우는 것을 막는다."""
    rulebook = "차례에는 자기 말 하나를 옮긴다."
    definition = {"moves": [], "metadata": {"coverage": [
        {"from": rulebook, "to": "moves[3]"}]}}

    faults = coverage_faults(definition, rulebook)
    assert faults and "does not exist" in faults[0]["message"]


def test_표현할_수_없는_줄은_unsupported로_보낼_수_있다():
    """못 옮긴 것을 조용히 버리는 것과, 못 옮겼다고 말하는 것은 다르다."""
    rulebook = "경매로 값을 부른다."
    definition = {"metadata": {"coverage": [{"from": rulebook, "to": "unsupported"}],
                               "unsupported": ["경매로 값을 부른다."]}}

    assert coverage_faults(definition, rulebook) == []


def test_coverage가_아예_없으면_그것이_결함이다():
    faults = coverage_faults({"metadata": {}}, "차례에는 자기 말 하나를 옮긴다.")
    assert faults and "missing" in faults[0]["message"]


def test_제목처럼_짧은_줄은_묻지_않는다():
    """규칙이 아닌 줄까지 매핑을 요구하면 모델이 억지로 채운다."""
    rulebook = "우물고누\n\n차례에는 자기 말 하나를 이어진 빈 자리로 옮긴다."
    definition = {"moves": [{"id": "m", "rule": "step"}], "metadata": {"coverage": [
        {"from": "차례에는 자기 말 하나를 이어진 빈 자리로 옮긴다.", "to": "moves[0]"}]}}

    assert coverage_faults(definition, rulebook) == []


@pytest.mark.asyncio
async def test_누락은_되먹임으로_돌아간다():
    """형식이 완전해도 규칙이 빠졌으면 통과가 아니다."""
    thin = json.loads(json.dumps(GOOD))
    thin["metadata"]["coverage"] = []
    fake = _Fake(json.dumps(thin), json.dumps(GOOD))

    result = await BoardgameImportService(fake).from_rulebook(RULEBOOK)

    assert result["faults"] == []
    assert result["attempts"] == 2
    assert "not accounted for" in fake.prompts[1]


# ── 수동 재시도: 화면이 본 것을 이어 준다 ────────────────────────

@pytest.mark.asyncio
async def test_직전_초안과_지적을_그대로_잇는다():
    """플레이아웃 판정은 TS 참조 엔진에만 있다(B3). 화면이 돌려 본 결과를 문장으로
    넘겨주면 여기서 이어 붙인다."""
    fake = _Fake(json.dumps(GOOD))
    previous = {"definition": {"id": "before", "moves": []},
                "faults": ["30판 중 한 판도 끝나지 않았습니다", "첫 수가 없습니다"]}

    await BoardgameImportService(fake).from_rulebook(RULEBOOK, previous=previous)

    sent = fake.prompts[0]
    assert '"id":"before"' in sent, "직전 초안을 보여 주지 않으면 무엇을 고칠지 모른다"
    assert "한 판도 끝나지 않았습니다" in sent
    assert RULEBOOK in sent, "룰북이 빠지면 고치다 원문을 잃는다"


@pytest.mark.asyncio
async def test_재시도는_맞았던_부분을_지키라고_말한다():
    """새로 쓰게 하면 맞았던 부분까지 흔들린다 — 측정에서 통째로 다시 만들다 게임을
    축소한 적이 있다."""
    fake = _Fake(json.dumps(GOOD))
    await BoardgameImportService(fake).from_rulebook(
        RULEBOOK, previous={"definition": {}, "faults": ["교착"]})

    sent = fake.prompts[0].lower()
    assert "keep everything that already matches" in sent
    assert "do not remove rules" in sent


@pytest.mark.asyncio
async def test_previous가_없으면_평소대로_돈다():
    fake = _Fake(json.dumps(GOOD))
    await BoardgameImportService(fake).from_rulebook(RULEBOOK)
    assert "playing it out showed" not in fake.prompts[0]


@pytest.mark.asyncio
async def test_끝까지_JSON이_아니면_결함_0으로_내보내지_않는다():
    """실측에서 파싱이 3회 다 실패했는데 `faults: []`로 나왔다 — 화면이 "형식 통과"로
    읽고 작가가 **빈 정의를 통과한 초안으로** 받았다."""
    fake = _Fake("not json", "still not json", "nope")
    result = await BoardgameImportService(fake).from_rulebook(RULEBOOK)

    assert result["definition"] == {}
    assert result["faults"], "판정할 정의가 없었다는 사실도 결함으로 말해야 한다"
    assert "valid JSON" in result["faults"][0]["message"]


# ── 커버리지 경로 ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("path", "exists"),
    [
        ("board", True),
        ("board.type", True),
        ("moves[1]", True),
        ("moves[1].hitReturn", True),   # 배포본이 실제로 적은 경로
        ("moves[1].off", True),          # false 인 필드도 **자리는 있다**
        ("winConditions[0].params.nodes[0]", True),
        ("unsupported", True),
        ("moves[9]", False),
        ("moves[1].nope", False),
        ("nope", False),
        ("moves[x]", False),
    ],
)
def test_커버리지_경로는_점을_따라간다(path: str, exists: bool) -> None:
    """처음 구현은 `moves[1]`까지만 알았다. 모델이 더 정확하게 `moves[1].hitReturn`을
    적으면 인덱스가 `"1].hitReturn"`이 되어 언제나 실패했다 — **정확할수록 벌을
    받았고**, 배포본이 루도 룰북에서 실제로 그 오탐을 냈다."""
    from app.domains.studio.services.boardgame_import_service import _path_exists

    definition = {
        "board": {"type": "nodeGraph"},
        "moves": [{"rule": "roll"}, {"rule": "trackMove", "hitReturn": True, "off": False}],
        "winConditions": [{"primitive": "raceToGoal", "params": {"nodes": ["s7"]}}],
    }
    assert _path_exists(definition, path) is exists

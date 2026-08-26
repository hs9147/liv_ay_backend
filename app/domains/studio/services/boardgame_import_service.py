"""룰북 → Game Definition 초안. **초안이지 정답이 아니다.**

작가가 가진 것은 산문이고 필요한 것은 정의다. 그 사이를 메우는 자리다.

**왜 LLM인가.** 같은 규칙이 사람마다 다르게 쓰인다("상대 말을 뛰어넘어 잡는다" /
"점프로 포획" / "건너뛰며 먹는다"). 문법을 고정하려면 작가에게 우리 문법으로 쓰라고
해야 하는데, 그러면 그건 룰북이 아니라 표기만 바꾼 JSON이다.

**왜 LLM 단독이 아닌가.** 이 도메인에서 LLM의 실패는 조용하다:
`lineOfN`을 쓰면서 `n`을 빠뜨리면 **스키마는 통과하고 게임은 오목이 된다.** 그래서
세 겹으로 받는다:

1. **닫힌 어휘** — 계약 스키마가 `rule`·`primitive`·`outcome`을 enum으로 못 박아 두었다.
   프롬프트에 그 목록을 그대로 싣고, 없는 것은 만들지 말라고 한다.
2. **기계 판정** — `schema_faults()`가 경로와 문구를 그대로 낸다
   (`/moves/9/withinNodes/0: ...`). 그걸 **되먹여** 고치게 한다. 사람이 읽고 고치는
   것보다 훨씬 빠르고, 이 되먹임 고리가 있다는 것이 LLM 쪽에 유리한 결정적 이유다.
3. **사람 확정** — 통과해도 **작가가 쓴 게임인지는 아무도 모른다.** 그래서 결과를
   룰북으로 되돌려 원문과 나란히 놓는 것이 수용 검사다(Studio 룰북 탭).

여기서 프리미티브를 새로 만들지 않는다. 룰북이 요구하는 메커닉이 계약에 없으면 순서는
여전히 계약 → TS 참조 엔진 → 픽스처 → 런타임이다(U3/B2). 변환기가 그 순서를 건너뛰게
해서는 안 되므로, 표현할 수 없으면 **표현할 수 없다고 말하게** 한다.
"""
from __future__ import annotations

import json
import logging

from app.domains.studio.contract import game_definition_schema, worked_examples
from app.domains.studio.services.boardgame_publish_service import schema_faults

logger = logging.getLogger(__name__)

# 되먹임 횟수. 한 번은 대개 형식 실수(빠진 필드)라 고쳐지고, 두 번째에도 남는 결함은
# 대개 "룰북에 그 규칙이 없다"는 뜻이라 더 돌려도 같은 자리를 맴돈다.
MAX_ATTEMPTS = 3

# 한 번에 돌려주는 커버리지 결함 수. 전부 실으면 되먹임이 길어지고, 모델이 앞쪽만
# 고치다 만다.
MAX_FAULTS_REPORTED = 8

_SYSTEM = """You convert a board game rulebook into a Game Definition JSON.

Hard rules:
- Output JSON only. No prose, no markdown fence.
- Use ONLY the enum values listed below. Never invent a rule name, primitive, or outcome.
- If the rulebook needs a mechanic that is not in the lists, do NOT approximate it with a
  different primitive. Put the sentence you could not express into
  `metadata.unsupported` (an array of strings) and leave that rule out.
- Do not add rules the rulebook does not state. A missing rule is recoverable; an invented
  one silently becomes a different game.
- Every winCondition that takes a parameter must carry it. `lineOfN` without `n` is a
  different game.
- **Copy the numbers the rulebook states** — board size, target score, piece counts,
  track length. Do not shrink them to something convenient. A ten-space track written
  as three spaces is a different game that happens to validate.
- **A move needs something to move.** If a rule places or moves pieces, `pieces[]` must
  actually list them; an empty `pieces` array means the game has no opening move and
  cannot start. When the rulebook says "plenty of stones", give each player enough to
  fill the board.
- **Account for every line of the rulebook.** Put a `metadata.coverage` array in the
  output: one entry per rulebook line, `{{"from": "<the line, quoted>", "to": "<where it
  went>"}}` where `to` is a path in your own JSON such as `moves[1]`, `winConditions[0]`,
  `board` or `pieces`. If a line states a rule you could not express, still list it with
  `"to": "unsupported"` and repeat it in `metadata.unsupported`. Writing this array is
  how you check yourself — a line you cannot point at is a rule you dropped.

Allowed values:
  board.type (with its required fields): {boards}
  moves[].rule: {rules}
  winConditions[].primitive: {primitives}
  winConditions[].outcome: {outcomes}

Top-level keys: {shape}

Worked examples — copy this SHAPE, not this content. The rulebook you are given is a
different game; its board, pieces, moves and win conditions come from the rulebook alone.

{examples}
"""


def _enum_at(schema: dict, *path: str) -> list[str]:
    node = schema
    for key in path:
        node = (node or {}).get(key, {})
    return list(node.get("enum") or [])


def allowed_vocabulary() -> dict[str, list[str]]:
    """계약이 못 박아 둔 어휘. **여기서 목록을 손으로 적지 않는다** — 스키마가 곧 목록이고,
    계약이 늘리면 프롬프트도 따라 늘어난다."""
    s = game_definition_schema()
    p = s.get("properties", {})
    return {
        "rules": _enum_at(p, "moves", "items", "properties", "rule"),
        "primitives": _enum_at(p, "winConditions", "items", "properties", "primitive"),
        "outcomes": _enum_at(p, "winConditions", "items", "properties", "outcome"),
    }


def board_topologies() -> list[str]:
    """`board.type`으로 쓸 수 있는 것과 각자의 필수 필드.

    이것을 빼먹었더니 모델이 그래프 보드를 만난 룰북에서 **"현재 스키마가 지원하지
    않는다"**며 보드를 통째로 버렸다. 스키마에는 nodeGraph가 있는데도 그랬다 —
    프롬프트가 말해 주지 않으면 없는 것이다.
    """
    board = game_definition_schema().get("properties", {}).get("board", {})
    out = []
    for variant in board.get("oneOf", []):
        props = variant.get("properties", {})
        name = (props.get("type") or {}).get("const")
        fields = [f for f in variant.get("required", []) if f != "type"]
        if name:
            out.append(f"{name}({', '.join(fields)})")
    return out


def _shape_hint() -> str:
    """최상위 키와 필수 항목. 구조는 아래 예시가 가르친다."""
    s = game_definition_schema()
    props = list((s.get("properties") or {}).keys())
    required = list(s.get("required") or [])
    return json.dumps({"topLevelKeys": props, "required": required}, ensure_ascii=False)


def _examples_block() -> str:
    """완성된 정의를 통째로 보여준다.

    **스키마 24KB를 싣는 대신 예시를 쓰는 이유**: 최상위 키 이름만 주었을 때 모델은
    `turn`을 `{"order": "clockwise"}`로, `pieces[]`를 `{"type","player"}`로 냈다.
    구조를 말로 설명하는 것보다 맞는 것을 한 번 보여주는 편이 짧고 정확하다.
    """
    return "\n\n".join(
        json.dumps(ex, ensure_ascii=False, separators=(",", ":"))
        for ex in worked_examples()
    )


def system_prompt() -> str:
    vocab = allowed_vocabulary()
    return _SYSTEM.format(
        rules=", ".join(vocab["rules"]),
        primitives=", ".join(vocab["primitives"]),
        outcomes=", ".join(vocab["outcomes"]),
        boards=", ".join(board_topologies()),
        shape=_shape_hint(),
        examples=_examples_block(),
    )


def parse_definition(raw: str) -> dict:
    """모델이 낸 문자열에서 JSON을 꺼낸다.

    울타리(```json)를 치는 경우가 있어 벗긴다. 그것 말고는 고쳐 주지 않는다 —
    깨진 JSON을 여기서 기워 맞추면 무엇이 잘못됐는지 되먹일 수 없다.
    """
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return json.loads(text)


def _lines_of(rulebook: str) -> list[str]:
    """룰북에서 **규칙을 말하는 줄**만 골라 낸다.

    제목처럼 짧은 줄은 뺀다 — 규칙이 아니고, 매핑을 요구하면 모델이 억지로 채운다.
    문장 단위로 더 잘게 쪼개지 않는 이유는 룰북이 자유 형식이라서다. 줄이면 작가가
    쓴 그대로이고, 무엇이 빠졌는지 지목할 때도 그 줄을 그대로 보여 줄 수 있다.
    """
    return [ln.strip() for ln in (rulebook or "").splitlines() if len(ln.strip()) >= 10]


def _norm(text: str) -> str:
    return "".join((text or "").split())


def _path_exists(definition: dict, path: str) -> bool:
    """`moves[1]`·`winConditions[0]`·`board`·`moves[1].hitReturn` 같은 경로가 실제로 있는가.

    모델이 매핑을 형식적으로만 채우는 것을 막는다 — 없는 자리를 가리키면 그 줄은
    반영되지 않은 것이다.

    **점 경로를 따라간다.** 처음 구현은 `moves[1]`까지만 알아서, 모델이 더 정확하게
    `moves[1].hitReturn`을 적으면 인덱스가 `"1].hitReturn"`이 되어 언제나 실패했다 —
    **정확할수록 벌을 받았다.** 배포본이 루도 룰북에서 실제로 그랬다.

    묻는 것은 값이 아니라 자리다. `hitReturn: false`도 있는 것이고, 없는 것과 다르다.
    """
    path = (path or "").strip()
    if not path or path == "unsupported":
        return True
    node: object = definition
    for segment in path.split("."):
        key, bracket, rest = segment.partition("[")
        key = key.strip()
        if key:
            # 값이 아니라 **자리**를 묻는다. `hitReturn: false`도 있는 것이다.
            if not isinstance(node, dict) or key not in node:
                return False
            node = node[key]
        while bracket:
            index, closed, rest = rest.partition("]")
            if not closed or not index.strip().isdigit():
                return False
            i = int(index.strip())
            if not isinstance(node, list) or i >= len(node):
                return False
            node = node[i]
            bracket, _, rest = rest.partition("[")
            bracket = "[" if _ else ""
            rest = rest if _ else ""
    return True


def coverage_faults(definition: dict, rulebook: str) -> list[dict]:
    """룰북의 어느 줄이 정의에 닿지 않았는가.

    **스키마가 못 보는 실패를 여기서 본다.** 실측에서 카드 게임은 "값만큼 치르고
    카드를 산다"를, 경주는 "나온 눈만큼 옮긴다"를 통째로 빠뜨렸고 둘 다 결함 0건이었다.
    형식은 완전하고 규칙만 없었다.

    `neverEnds` 같은 플레이아웃 신호보다 이르고 곧다 — 고칠 자리가 문장으로 지목된다.
    """
    coverage = (definition.get("metadata") or {}).get("coverage")
    lines = _lines_of(rulebook)
    if not lines:
        return []

    if not isinstance(coverage, list):
        return [{"path": "/metadata/coverage",
                 "message": "missing: map every rulebook line to where it went"}]

    mapped = {_norm(e.get("from", "")): e.get("to", "")
              for e in coverage if isinstance(e, dict)}

    faults = []
    for line in lines:
        key = _norm(line)
        hit = next((v for k, v in mapped.items() if k and (k in key or key in k)), None)
        if hit is None:
            faults.append({
                "path": "/metadata/coverage",
                "message": f'rulebook line not accounted for: "{line[:80]}"',
            })
        elif not _path_exists(definition, hit):
            faults.append({
                "path": "/metadata/coverage",
                "message": f'"{line[:50]}" points at {hit}, which does not exist',
            })
        if len(faults) >= MAX_FAULTS_REPORTED:
            break
    return faults


def retry_message(faults: list[dict]) -> str:
    """결함을 **경로째** 돌려준다. 요약하면 모델이 어느 자리를 고쳐야 하는지 잃는다.

    **축소를 막는 문구가 함께 간다.** 실측에서 되먹임을 받은 모델이 결함을 없애는
    가장 쉬운 길을 택했다 — 보드와 규칙을 통째로 버리고 최소 정의를 냈다
    (`id: "minimal-game-fixed"`, `"generic-game"`). 결함 0건이 되었고 게임은 사라졌다.
    스키마는 그것을 잡지 못한다. 유효하지만 다른 게임이기 때문이다.
    """
    lines = "\n".join(f"- {f['path']}: {f['message']}" for f in faults)
    return (
        "The JSON you produced violates the contract schema at these paths. "
        "Fix exactly these and output the whole corrected JSON again.\n"
        + lines
        + "\n\nDo NOT delete the board, pieces, moves or win conditions to make an error "
          "go away, and do not replace them with simpler ones. Every rule the rulebook "
          "states must still be there after the fix. A definition that validates but has "
          "lost the game is worse than one that still carries faults — if you genuinely "
          "cannot express something, leave it in metadata.unsupported instead of dropping "
          "it silently.\n\nIf a fault says a rulebook line is not accounted for, either "
          "implement that line and point metadata.coverage at where it went, or — when it "
          "truly cannot be expressed — map it to \"unsupported\" and repeat it in "
          "metadata.unsupported. Do not drop the line from coverage."
    )


class BoardgameImportService:
    def __init__(self, vertex=None):
        # 주입 가능하게 두는 이유는 검사 때문이다 — 실제 모델을 부르지 않고도
        # 되먹임 고리와 판정을 확인할 수 있어야 한다.
        self._vertex = vertex

    def _client(self):
        if self._vertex is None:
            from app.shared.vertex_ai_service import VertexAIService
            self._vertex = VertexAIService()
        return self._vertex

    async def from_rulebook(
        self, rulebook: str, locale: str = "ko", previous: dict | None = None,
    ) -> dict:
        """룰북 텍스트 → 초안. 통과 여부와 **무관하게** 결함을 함께 돌려준다.

        결함이 비었다고 "맞다"는 뜻이 아니다. 스키마를 통과한 정의가 작가의 게임인지는
        사람만 안다 — 그래서 화면이 이 결과를 룰북으로 되돌려 원문과 나란히 놓는다.
        """
        vertex = self._client()
        message = f"Rulebook ({locale}):\n\n{rulebook.strip()}"
        if previous:
            # **화면이 본 것을 그대로 잇는다.** 스키마는 통과했지만 게임이 되지 않는
            # 판정(끝나지 않는다·교착)은 여기서 만들 수 없다 — 그 판정은 TS 참조
            # 엔진에만 있고(B3), 화면이 이미 돌려 본 뒤 문장으로 넘겨준다.
            message += "\n\n" + _revision_message(previous)
        definition: dict = {}
        faults: list[dict] = []
        parse_error = ""

        for attempt in range(1, MAX_ATTEMPTS + 1):
            # 지시는 **시스템 자리**로, 룰북과 되먹임은 사용자 메시지로. 하나로 합치면
            # 모델이 지시를 자료의 일부로 읽는다 — 첫 실측에서 실제로 그랬다.
            raw, _cost = await vertex.generate_json(
                system_prompt(), message, max_output_tokens=8192)
            try:
                definition = parse_definition(raw)
                parse_error = ""
            except (json.JSONDecodeError, TypeError) as e:
                # 파싱 실패도 되먹인다 — 사람에게 "JSON이 아니다"라고 넘기면 할 일이 없다.
                parse_error = str(e)
                message = (
                    "Your previous output was not valid JSON "
                    f"({parse_error}). Output the whole Game Definition as JSON only."
                )
                continue

            # 형식과 **누락**을 함께 본다. 스키마만 보면 "형식은 완전하고 규칙만 없는"
            # 정의가 통과한다 — 실측에서 두 번 그랬다.
            faults = schema_faults(definition) + coverage_faults(definition, rulebook)
            if not faults:
                return _result(definition, [], attempt, "")
            message = retry_message(faults)

        if parse_error:
            # **파싱 실패를 결함 0으로 내보내면 안 된다.** 화면이 "형식 통과"로 읽고,
            # 작가는 빈 정의를 통과한 초안으로 받는다 — 실측에서 실제로 그랬다
            # (`definition: {}`, `faults: []`). 결함 목록은 화면이 판정에 쓰는 값이므로,
            # 판정할 정의가 아예 없었다는 사실도 그 목록으로 말해야 한다.
            faults = [{"path": "/", "message": f"model did not return valid JSON: {parse_error}"}]
        return _result(definition, faults, MAX_ATTEMPTS, parse_error)


def _revision_message(previous: dict) -> str:
    """직전 초안을 **고치는** 요청. 새로 쓰라고 하지 않는다.

    새로 쓰게 하면 맞았던 부분까지 흔들린다 — 측정에서 되먹임을 받은 모델이 통째로
    다시 만들다 게임을 축소한 적이 있다. 고칠 자리를 지목하고 나머지는 지키게 한다.
    """
    definition = json.dumps(previous.get("definition") or {}, ensure_ascii=False,
                            separators=(",", ":"))
    faults = "\n".join(f"- {f}" for f in (previous.get("faults") or []))
    return (
        "You produced this definition for the rulebook above:\n"
        f"{definition}\n\n"
        "It passes the schema, but playing it out showed these problems:\n"
        f"{faults}\n\n"
        "Fix them and output the whole corrected JSON again. Keep everything that already "
        "matches the rulebook — do not rewrite the parts that are fine, and do not remove "
        "rules to make a problem go away."
    )


def _result(definition: dict, faults: list[dict], attempts: int, parse_error: str) -> dict:
    unsupported = ((definition.get("metadata") or {}).get("unsupported")
                   if isinstance(definition, dict) else None)
    return {
        "definition": definition,
        "faults": faults,
        "attempts": attempts,
        "parse_error": parse_error,
        # 모델이 "이건 표현할 수 없다"고 말한 문장들. **비어 있는 것이 좋은 신호는
        # 아니다** — 못 옮긴 규칙을 조용히 빠뜨렸을 수도 있다. 작가가 대조해야 한다.
        "unsupported": unsupported or [],
    }

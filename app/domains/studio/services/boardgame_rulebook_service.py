"""Definition → 룰북. **플레이어가 게임을 열기 전에 읽는 것.**

지금까지 규칙은 세 자리에 있었고 셋 다 플레이어를 위한 것이 아니었다:
Print & Play PDF는 인쇄물이고, Studio의 룰북 탭은 작가 검토용이며, universe 목록은
이름과 평점만 준다. **게임 섹션에서 실행을 누르는 사람은 무슨 게임인지 모른 채 판을
마주한다** — 51개가 전부 다른 게임인데 안내는 "말을 누르고 노란 원을 누르라" 한 줄이다.

절 구성은 Print & Play와 같다(`boardgame_pnp_service`). 같은 Definition에서 같은 것을
뽑으므로 인쇄물과 화면이 어긋나면 안 된다. **아직 두 곳에 있다** — PnP는 자기 조판
코드 안에서 같은 절을 만든다. 한쪽을 고치면 다른 쪽도 봐야 하고, PnP가 이 모듈을 쓰도록
합치는 것은 후속 항목이다(결정 32의 "사본을 만들지 않는다"에 아직 못 미친다).

여기서 규칙을 해석하지 않는다. 프리미티브 이름을 사람 말로 바꾸는 것까지가 전부이고,
정의에 없는 것은 만들어 내지 않는다. 엔진이 읽는 것과 다른 말을 하는 순간 룰북은
플레이어를 잘못 인도한다.
"""
from __future__ import annotations

# 프리미티브 → 사람 말. **닫힌 목록이다** — 계약이 프리미티브를 늘릴 때만 늘어나고,
# 그때는 계약 → TS 참조 엔진 → 픽스처 순서를 이미 거친다(U3/B2).
#
# 모르는 프리미티브는 이름 그대로 남긴다. "알 수 없는 규칙"으로 덮으면 계약이 앞서
# 나갔다는 사실이 화면에서 사라진다.
_WIN_KO = {
    "lineOfN": "한 줄에 {n}개를 먼저 잇는다",
    "elimination": "상대를 모두 없앤다",
    "teamElimination": "상대 팀을 모두 없앤다",
    "noLegalMoves": "둘 수 있는 수가 없다",
    "threshold": "정해진 값에 먼저 닿는다",
    "teamThreshold": "팀이 정해진 값에 먼저 닿는다",
    "raceToGoal": "목표 지점에 먼저 닿는다",
    "roundLimit": "정해진 라운드가 끝난다",
    "pileLimit": "더미가 바닥난다",
    "rejectionLimit": "제안이 정해진 횟수만큼 거절된다",
    "strikeLimit": "실책이 정해진 횟수에 이른다",
    "allPassed": "모두가 넘긴다",
    "sequenceComplete": "정해진 순서를 끝낸다",
    "teamParity": "팀 구성으로 갈린다",
    "isThreatened": "왕이 잡힐 자리에 놓인다",
    "majority": "과반을 차지한다",
    "setCollection": "정해진 세트를 모은다",
    "all": "아래를 모두 만족한다",
}
_WIN_EN = {
    "lineOfN": "first to line up {n} in a row",
    "elimination": "remove every opposing piece",
    "teamElimination": "remove every piece of the opposing team",
    "noLegalMoves": "no legal move remains",
    "threshold": "first to reach the target value",
    "teamThreshold": "first team to reach the target value",
    "raceToGoal": "first to reach the goal",
    "roundLimit": "the set number of rounds ends",
    "pileLimit": "a pile runs out",
    "rejectionLimit": "proposals are rejected the set number of times",
    "strikeLimit": "strikes reach the limit",
    "allPassed": "everyone passes",
    "sequenceComplete": "a required sequence is completed",
    "teamParity": "decided by team composition",
    "isThreatened": "the royal piece stands where it can be taken",
    "majority": "hold the majority",
    "setCollection": "collect a required set",
    "all": "all of the following hold",
}

_OUTCOME_KO = {
    "subjectWins": "그 사람이 이긴다",
    "activeLoses": "차례인 사람이 진다",
    "mostPointsWins": "점수가 가장 높은 사람이 이긴다",
    "draw": "무승부",
}
_OUTCOME_EN = {
    "subjectWins": "that player wins",
    "activeLoses": "the active player loses",
    "mostPointsWins": "the highest score wins",
    "draw": "a draw",
}

_RULE_KO = {
    "step": "인접한 칸으로 옮긴다",
    "place": "빈 칸에 놓는다",
    "play": "카드를 낸다",
    "playSequence": "손에서 순서를 지정해 낸다",
    "buy": "값을 치르고 산다",
    "gain": "받는다",
    "draw": "뽑는다",
    "jump-capture": "뛰어넘어 잡는다",
    "slide-adjacent-empty": "빈 이웃 칸으로 민다",
    "pass": "넘긴다",
    "vote": "공개로 투표한다",
    "questVote": "비공개로 투표한다",
    "propose": "제안한다",
    "approve": "제안에 찬반을 낸다",
    "bid": "값을 부른다",
    "roll": "주사위를 굴린다",
    "trackMove": "나온 눈만큼 말을 옮긴다",
    "hold": "멈추고 점수를 챙긴다",
    "trade": "교환한다",
}
_RULE_EN = {
    "step": "move to an adjacent space",
    "place": "place on an empty space",
    "play": "play a card",
    "playSequence": "play from hand by position",
    "buy": "pay the cost and buy",
    "gain": "gain",
    "draw": "draw",
    "jump-capture": "jump over and capture",
    "slide-adjacent-empty": "slide into an empty neighbour",
    "pass": "pass",
    "vote": "vote in the open",
    "questVote": "vote in secret",
    "propose": "propose",
    "approve": "approve or reject a proposal",
    "bid": "name a bid",
    "roll": "roll the dice",
    "trackMove": "move a pawn as many spaces as the die shows",
    "hold": "stop and bank the score",
    "trade": "trade",
}

# 규칙 이름은 수의 **종류**만 말한다. 수식어 필드는 그 수가 실제로 무엇을 하는지를
# 정하고, 빠지면 룰북이 게임을 잘못 설명한다 — 루도에서 잡기가 사라지는 식이다.
#
# **정직 기록:** 여기 있는 것은 이 표가 덮는 전부다. 계약의 필드 셀은 16개이고,
# 체스 룰북은 아직 13줄 전부가 "인접한 칸으로 옮긴다"로 나온다 — 더블스텝·앙파상·
# 캐슬링·프로모션이 하나도 표현되지 않는다. 그 갭은 이 증분보다 크고 별도 판단이다.
_MODIFIER_KO = {
    "hitReturn": "상대 말이 있는 칸에 닿으면 그 말은 처음 자리로 돌아간다",
}
_MODIFIER_EN = {
    "hitReturn": "landing on an opposing pawn sends it back to where it started",
}

_SECTION_KO = {"note": "", "actions": "할 수 있는 것", "ending": "게임이 끝나는 조건", "scoring": "점수"}
_SECTION_EN = {"note": "", "actions": "What you can do", "ending": "How the game ends", "scoring": "Scoring"}


def _localized(text, locale: str) -> str:
    """LocalizedText에서 요청 locale, 없으면 ko, 없으면 아무거나."""
    if isinstance(text, str):
        return text
    if not isinstance(text, dict) or not text:
        return ""
    return text.get(locale) or text.get("ko") or next(iter(text.values()))


def _tables(locale: str):
    ko = locale.split("-")[0] == "ko"
    return (
        (_RULE_KO, _WIN_KO, _OUTCOME_KO, _SECTION_KO, _MODIFIER_KO) if ko
        else (_RULE_EN, _WIN_EN, _OUTCOME_EN, _SECTION_EN, _MODIFIER_EN)
    )


def rulebook(definition: dict, locale: str = "ko") -> dict:
    """Definition → 절 목록. 렌더링은 부르는 쪽이 한다(PDF·화면·앱).

    깨진 초안도 저장되는 저장소이므로 없는 절은 그냥 건너뛴다 — 룰북이 실패하는 것보다
    불완전한 룰북이 쓸모 있다(PnP가 같은 태도를 취한다).
    """
    d = definition or {}
    rule_t, win_t, outcome_t, section_t, modifier_t = _tables(locale)
    ko = locale.split("-")[0] == "ko"

    sections: list[dict] = []

    # `metadata.note`는 넣지 않는다. 그건 **설계 노트**다 — 어떤 매트릭스 셀을
    # 실행하려고 만든 축소형인지를 영어로 적어 둔 개발자용 글이고, 플레이어에게는
    # 자기 게임 설명으로 읽힌다. 작가 검토용 룰북(Studio)은 그것도 보여주지만
    # 여기는 플레이어가 읽는 자리다.

    moves = d.get("moves") or []
    if moves:
        lines = []
        for mv in moves:
            rule = mv.get("rule", "")
            text = rule_t.get(rule, rule)
            extra = []
            if mv.get("kind"):
                extra.append(f"{mv['kind']}")
            if mv.get("cost"):
                cost = ", ".join(f"{k}×{v}" for k, v in (mv["cost"] or {}).items())
                extra.append(("비용 " if ko else "cost ") + cost)
            # 누가 쓸 수 있는 수인지는 규칙의 일부다 — 빠지면 비대칭 게임에서
            # 모든 수가 모두에게 열린 것처럼 읽힌다.
            if isinstance(mv.get("players"), list):
                extra.append(("" if ko else "") + ", ".join(mv["players"]))
            if extra:
                text = f"{text} ({' · '.join(extra)})"
            # 수식어는 괄호 밖의 문장이다 — 누가 쓰는 수인지가 아니라 그 수가
            # 무엇을 하는지이므로, 읽는 사람에게는 규칙 본문과 같은 무게다.
            for field, sentence in modifier_t.items():
                if mv.get(field):
                    text = f"{text}. {sentence}"
            lines.append({"label": mv.get("id", ""), "text": text})
        sections.append({"key": "actions", "title": section_t["actions"], "lines": lines})

    wins = d.get("winConditions") or []
    if wins:
        lines = []
        for wc in wins:
            primitive = wc.get("primitive", "")
            params = wc.get("params") or {}
            text = win_t.get(primitive, primitive)
            if "{n}" in text:
                text = text.replace("{n}", str(params.get("n", "?")))
            outcome = outcome_t.get(wc.get("outcome", ""), wc.get("outcome", ""))
            lines.append({"text": f"{text} → {outcome}"})
        sections.append({"key": "ending", "title": section_t["ending"], "lines": lines})

    objectives = d.get("objectives") or []
    if objectives:
        lines = []
        for obj in objectives:
            who = f" ({obj['player']})" if obj.get("player") else ""
            pt = f"{obj.get('points', 0)}" + ("점" if ko else "pt")
            lines.append({
                "label": obj.get("id", ""),
                "text": f"{obj.get('primitive', '')} = {pt}{who}",
            })
        sections.append({"key": "scoring", "title": section_t["scoring"], "lines": lines})

    return {
        "title": _localized((d.get("metadata") or {}).get("name"), locale) or d.get("id", ""),
        "players": len(d.get("players") or []),
        "sections": sections,
    }

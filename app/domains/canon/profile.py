"""인물 노트 — 원작 인물을 '연기'할 수 있게 기질·말투·욕구·표현 방식·선을 정리한다.

인물 카드는 이름·소속·한 줄 소개뿐이라 장면마다 말투와 성격이 흔들렸다. 도서관을 지은 뒤
비중 있는 인물마다 노트를 한 번 만들어 canon_characters.profile(JSON 글)에 둔다.
줄거리·운명·정체 반전은 쓰지 않는다 — 플레이어가 아직 모르는 미래가 새면 안 된다.
"""
import asyncio
import json
import logging

from app.domains.canon.build import Llm, parse_json
from app.domains.canon.store import CanonStore

logger = logging.getLogger(__name__)

PROFILE_LIMIT = 80        # 비중 순으로 이만큼만(단역은 카드로 충분하다)
MIN_APPEARANCES = 2
ROLE_LINES = 30           # 노트에 쓰는 행적은 처음 이만큼(뒤 사건이 성격 묘사로 새지 않게)
CONCURRENCY = 4
KEYS = ("temperament", "speech", "lines", "wants", "expression", "limits")

PROFILE_SYSTEM = """너는 소설 인물을 연기할 배우에게 줄 인물 노트를 쓰는 각본가다.
인물 카드와 원작에서 이 인물이 한 일들을 보고 JSON 하나를 낸다. 출력은 한국어.
줄거리·운명·정체의 반전은 쓰지 않는다. 성격과 말하는 법, 마음이 움직이는 방식만 쓴다.
{"temperament": "기질 한두 문장(평소 어떤 사람이고 무엇에 쉽게 흔들리나)",
 "speech": "말투: 존대·하대, 스스로와 상대를 부르는 말, 어휘의 결, 말버릇",
 "lines": ["이 말투로 새로 지은 짧은 대사 예 2개(원작 문장을 베끼지 않는다)"],
 "wants": "가장 원하는 것과 끝까지 지키려는 것",
 "expression": "속마음이 겉으로 나오는 방식(화날 때·기쁠 때·숨길 때)",
 "limits": "어떤 상황에서도 하지 않는 일"}"""


def load_profile(card: dict) -> dict:
    raw = card.get("profile")
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}


def profile_text(card: dict) -> str:
    """장면 프롬프트에 붙이는 한 덩어리. 노트가 없으면 빈 글."""
    p = load_profile(card)
    if not p:
        return ""
    lines = " / ".join(f"\"{s}\"" for s in (p.get("lines") or [])[:2])
    parts = [("기질", p.get("temperament")), ("말투", p.get("speech")), ("말 예", lines),
             ("원하는 것", p.get("wants")), ("표현", p.get("expression")), ("하지 않는 일", p.get("limits"))]
    return "; ".join(f"{k}: {v}" for k, v in parts if v)


async def build_profiles(store: CanonStore, content_id: str, llm: Llm, limit: int = PROFILE_LIMIT,
                         only_missing: bool = False) -> int:
    """비중 있는 인물의 노트를 만든다. 한 사람이 실패해도 나머지는 계속한다. 만든 수를 돌려준다."""
    chars = [c for c in await store.get("canon_characters", content_id)
             if (c.get("appearances") or 0) >= MIN_APPEARANCES and not (only_missing and load_profile(c))]
    chars = sorted(chars, key=lambda c: -(c.get("appearances") or 0))[:limit]
    if not chars:
        return 0
    roles: dict[str, list[tuple[int, str]]] = {}
    for a in await store.get("canon_appearances", content_id):
        if a.get("role"):
            roles.setdefault(a["character_id"], []).append((a["chapter_no"], a["role"]))
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(c: dict) -> bool:
        done = sorted(roles.get(c["character_id"], []))[:ROLE_LINES]
        user = (f"인물: {c['name']}" + (f" (별칭: {', '.join(c.get('aliases') or [])})" if c.get("aliases") else "")
                + f"\n소속: {c.get('faction', '')}\n소개: {c.get('description', '')}\n\n원작에서 한 일:\n"
                + "\n".join(f"- {n}회: {r}" for n, r in done))
        async with gate:
            try:
                spec = parse_json(await llm(PROFILE_SYSTEM, user, 1024))
            except Exception as e:                     # 한 사람 실패로 도서관을 버리지 않는다
                logger.warning(f"canon profile {content_id}/{c['character_id']} failed: {e}")
                return False
        note = {k: spec[k] for k in KEYS if spec.get(k)}
        if not note:
            return False
        await store.update_character(content_id, c["character_id"],
                                     {"profile": json.dumps(note, ensure_ascii=False)})
        return True

    made = sum(await asyncio.gather(*(one(c) for c in chars)))
    logger.info(f"canon {content_id}: {made}/{len(chars)} profiles")
    return made

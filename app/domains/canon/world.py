"""세계 노트 — 원작 세계를 '살아 있게' 그릴 설정(시대·땅·사회·규칙·말씨·서술의 결)과 장소 색인.

도서관에는 줄거리·인물·사건만 있어 장면마다 시대감과 관습이 흔들렸고, 그림 생성이 읽는
시대(era)는 옛 필드라 새 작품에서는 늘 비어 있었다. 짓기 끝에 노트를 한 번 만들어
contents_private.canon.world에 둔다. 앞부분(처음 두 대목·원문 첫머리)만 보고 쓴다 —
뒤에서 드러나는 세계의 비밀이 첫 장면에 새면 안 된다.
"""
import logging
from collections import Counter

from app.domains.canon.build import Llm, parse_json

logger = logging.getLogger(__name__)

OPENING_CHARS = 4000      # 원문 첫머리를 이만큼 보여 준다(문체·말씨를 잡으려고)
EARLY_CHAPTERS = 20       # 요약은 처음 이만큼의 회만
MAX_PLACES = 8
KEYS = ("era", "era_en", "land", "society", "rules", "speech", "tone")

WORLD_SYSTEM = """너는 원작 소설을 인터랙티브 이야기로 옮길 때 진행자에게 줄 세계 설정 노트를 쓰는 편집자다.
원작 첫머리와 앞부분 요약, 자주 나오는 장소를 보고 JSON 하나를 낸다. 출력은 한국어(era_en만 영어).
앞부분에서 드러난 것만 쓴다. 뒤에서 밝혀질 비밀·반전·결말은 쓰지 않는다.
{"era": "시대와 무대 한 줄(예: 후한 말, 황건적이 일어난 중국)",
 "era_en": "English, one short phrase for image prompts (e.g. late Eastern Han dynasty China, 2nd century)",
 "land": "지리와 주요 장소의 분위기 두세 문장",
 "society": "신분·권력·세력 구도와 관습 두세 문장",
 "rules": "이 세계에서 되는 것과 안 되는 것(기술 수준, 초자연, 돈·이동·통신) 두세 문장",
 "speech": "사람들이 말하는 법(존대·호칭 관습, 시대 어휘)",
 "tone": "서술의 결(문체, 분위기, 잔혹함·유머의 정도)"}"""


def world_text(world: dict) -> str:
    """장면 프롬프트에 붙이는 한 덩어리. 노트가 없으면 빈 글."""
    parts = [("시대", world.get("era")), ("땅", world.get("land")), ("사회", world.get("society")),
             ("규칙", world.get("rules")), ("말씨", world.get("speech")), ("서술", world.get("tone"))]
    return "\n".join(f"- {k}: {v}" for k, v in parts if v)


def places_up_to(events: list[dict], pointer: int) -> list[tuple[str, int]]:
    """pointer까지 사건에 나온 장소, 자주 나온 순(장소, 처음 나온 회)."""
    count, first = Counter(), {}
    for e in events:
        p = (e.get("place") or "").strip()
        if p and e["chapter_no"] <= pointer:
            count[p] += 1
            first[p] = min(first.get(p, e["chapter_no"]), e["chapter_no"])
    return [(p, first[p]) for p, _ in count.most_common(MAX_PLACES)]


async def build_world(text: str, chapter_summaries: list[tuple[int, str]], events: list[dict], llm: Llm) -> dict:
    """세계 노트. 실패하면 빈 노트 — 세계 노트 하나로 도서관을 버리지 않는다."""
    early = [f"[{n}회] {s}" for n, s in sorted(chapter_summaries)[:EARLY_CHAPTERS] if s]
    places = places_up_to(events, EARLY_CHAPTERS)
    user = (f"# 원작 첫머리\n{text.strip()[:OPENING_CHARS]}\n\n# 앞부분 요약\n" + "\n".join(early)
            + ("\n\n# 자주 나오는 장소\n" + ", ".join(p for p, _ in places) if places else ""))
    try:
        spec = parse_json(await llm(WORLD_SYSTEM, user, 2048))
    except Exception as e:
        logger.warning(f"canon world note failed: {e}")
        return {}
    return {k: str(spec[k]).strip() for k in KEYS if spec.get(k)}

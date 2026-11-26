"""원문 → 회(chapter) → 조각(chunk). LLM·저장소와 무관한 순수 함수만 둔다."""
from dataclasses import dataclass
import re

# 제목 줄: 第一回 / 第12回 / 제1회 / 제 12 회 / Chapter 3 / CHAPTER XII
_HEADING = re.compile(
    r"^[ \t　]*("
    r"第[0-9零〇一二三四五六七八九十百千]+[回章]"
    r"|제[ \t]*[0-9]+[ \t]*[회장]"
    r"|chapter[ \t]+(?:[0-9]+|[ivxlcdm]+)\b"
    r")[^\n]*$",
    re.IGNORECASE | re.MULTILINE,
)

SECTION_SIZE = 8000
CHUNK_SIZE = 1500
CHUNK_OVERLAP = 200


@dataclass(frozen=True)
class Chapter:
    no: int        # 1부터
    title: str
    start: int     # 원문 안의 위치 [start, end)
    end: int


def split_chapters(text: str) -> list[Chapter]:
    """제목 줄로 회를 나눈다. 제목 줄이 없으면 문단 경계에서 SECTION_SIZE 안팎으로 자른다.
    첫 제목 앞의 글(서문 등)은 첫 회에 붙인다."""
    heads = list(_HEADING.finditer(text))
    if heads:
        bounds = [0] + [m.start() for m in heads[1:]] + [len(text)]
        titles = [m.group(0).strip() for m in heads]
        return [Chapter(i + 1, titles[i], bounds[i], bounds[i + 1]) for i in range(len(heads))]
    chapters, start = [], 0
    while start < len(text):
        end = min(start + SECTION_SIZE, len(text))
        if end < len(text):
            cut = text.rfind("\n", start + SECTION_SIZE // 2, end)
            end = cut + 1 if cut != -1 else end
        chapters.append(Chapter(len(chapters) + 1, f"§{len(chapters) + 1}", start, end))
        start = end
    return chapters


def split_chunks(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """한 회의 글을 겹치는 조각으로. 빈 조각은 내지 않는다."""
    text = text.strip()
    if not text:
        return []
    step = size - overlap
    return [text[i:i + size] for i in range(0, max(len(text) - overlap, 1), step) if text[i:i + size].strip()]


def estimate_tokens(text: str) -> int:
    """토큰 어림: 한글·한자·가나는 1자 ≈ 1토큰, 나머지는 4자 ≈ 1토큰."""
    wide = sum(1 for ch in text if ord(ch) >= 0x1100)
    return wide + (len(text) - wide + 3) // 4

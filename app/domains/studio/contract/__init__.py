"""벤더링된 계약 스키마 접근점.

읽기는 프로세스당 한 번이다 — 스키마는 배포 산출물에 고정돼 있고 실행 중 바뀌지 않는다.
"""
import json
from functools import lru_cache
from pathlib import Path

_HERE = Path(__file__).resolve().parent

CONTRACT_VERSION = (_HERE / "VERSION").read_text(encoding="utf-8").strip()


@lru_cache(maxsize=1)
def game_definition_schema() -> dict:
    return json.loads((_HERE / "schema" / "game-definition.schema.json").read_text(encoding="utf-8"))

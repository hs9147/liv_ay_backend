"""벤더링된 계약 스키마 접근점.

읽기는 프로세스당 한 번이다 — 스키마는 배포 산출물에 고정돼 있고 실행 중 바뀌지 않는다.
"""
import json
from functools import lru_cache
from pathlib import Path

_HERE = Path(__file__).resolve().parent

CONTRACT_VERSION = (_HERE / "VERSION").read_text(encoding="utf-8").strip()


@lru_cache(maxsize=1)
def worked_examples() -> list[dict]:
    """완성된 정의 몇 개. **스키마보다 구조를 잘 가르친다.**

    룰북 변환기가 쓴다 — 최상위 키 이름만 주었을 때 모델은 `turn`이 무엇인지 알아내지
    못하고 `{"order": "clockwise"}` 같은 것을 냈다.

    검증에 쓰는 룰북과 겹치는 게임은 넣지 않는다(`sync_contract.py`의 EXAMPLES 주석).
    """
    folder = _HERE / "examples"
    if not folder.is_dir():
        return []
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted(folder.glob("*.json"))]


@lru_cache(maxsize=1)
def game_definition_schema() -> dict:
    return json.loads((_HERE / "schema" / "game-definition.schema.json").read_text(encoding="utf-8"))

"""OpenAPI 경로 스냅숏 계약 테스트.

라우트 경로/메서드가 바뀌면 이 테스트가 실패한다. 의도된 변경이면

    UPDATE_OPENAPI_SNAPSHOT=1 pytest tests/test_openapi_snapshot.py

로 스냅숏을 재생성하고, 같은 파일을 프론트엔드
liv_ay_frontend/test/core/openapi_paths.json 에도 복사한다
(프론트의 api_paths_contract_test.dart 가 이 사본과 대조한다).
"""
import json
import os
from pathlib import Path

SNAPSHOT = Path(__file__).parent / "openapi_paths.json"


def _current_paths() -> dict:
    from app.entrypoints.app_api import app

    app.openapi_schema = None  # 다른 테스트가 캐시한 스키마 무시, 항상 재생성
    spec = app.openapi()
    return {
        path: sorted(method.upper() for method in methods if method != "parameters")
        for path, methods in sorted(spec["paths"].items())
        # 다른 테스트(test_idempotency_middleware 등)가 공유 app에 등록하는
        # /test/* 라우트는 계약이 아니므로 제외
        if not path.startswith("/test/")
    }


def test_openapi_paths_snapshot():
    current = _current_paths()

    if os.environ.get("UPDATE_OPENAPI_SNAPSHOT") == "1":
        SNAPSHOT.write_text(
            json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    assert SNAPSHOT.exists(), (
        "스냅숏이 없습니다. UPDATE_OPENAPI_SNAPSHOT=1 pytest 로 생성하세요."
    )
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    added = sorted(set(current) - set(snapshot))
    removed = sorted(set(snapshot) - set(current))
    changed = sorted(
        p for p in set(current) & set(snapshot) if current[p] != snapshot[p]
    )
    assert current == snapshot, (
        f"OpenAPI 경로가 스냅숏과 다릅니다.\n"
        f"  추가된 경로: {added}\n"
        f"  삭제된 경로: {removed}\n"
        f"  메서드 변경: {changed}\n"
        f"의도된 변경이면 UPDATE_OPENAPI_SNAPSHOT=1 pytest 로 재생성 후 "
        f"프론트엔드 test/core/openapi_paths.json 에도 복사하세요."
    )

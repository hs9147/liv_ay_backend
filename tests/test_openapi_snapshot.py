"""OpenAPI 경로 스냅숏 계약 테스트.

라우트 경로/메서드가 바뀌면 이 테스트가 실패한다. 의도된 변경이면

    UPDATE_OPENAPI_SNAPSHOT=1 pytest tests/test_openapi_snapshot.py

로 스냅숏을 재생성하고, 같은 파일을 프론트엔드
liv_ay_frontend/test/core/openapi_paths.json 과 liv_ay_universe/test/core/openapi_paths.json
에도 복사한다 (두 앱의 경로 계약 검사가 이 사본과 대조한다).

**배포 단위별로 나눠 적는다.** 앱은 이제 두 곳을 부른다 — 대부분은 app-api,
미디어는 media-api다. 합쳐서 적으면 "백엔드 어딘가에는 있다"까지만 보게 되고,
**앱이 미디어 경로를 app-api로 부르는 실수**를 못 잡는다. 그게 지금 실제로
깨지는 방식이다(라우트가 media-api로 옮겨 갔다).
"""
import json
import os
from pathlib import Path

SNAPSHOT = Path(__file__).parent / "openapi_paths.json"


def _paths(app) -> dict:
    app.openapi_schema = None  # 다른 테스트가 캐시한 스키마 무시, 항상 재생성
    spec = app.openapi()
    return {
        path: sorted(method.upper() for method in methods if method != "parameters")
        for path, methods in sorted(spec["paths"].items())
        # 다른 테스트가 공유 app에 등록하는 /test/* 라우트는 계약이 아니므로 제외
        if not path.startswith("/test/")
    }


def _current() -> dict:
    from app.entrypoints.app_api import app as app_api
    from app.entrypoints.media_api import app as media_api
    from app.entrypoints.studio_api import app as studio_api
    from app.entrypoints.universe_api import app as universe_api

    return {
        "app": _paths(app_api),
        "media": _paths(media_api),
        # universe 앱은 이쪽만 부른다. 여기 없으면 그 앱의 21개 경로가 **아무
        # 계약에도 묶이지 않는다** — 라우트 이름이 바뀌면 앱이 404를 받고 화면에는
        # "목록을 불러오지 못했습니다"만 뜬다.
        "universe": _paths(universe_api),
        # studio 웹은 경로 계약 검사를 두지 않는다(비교할 사본이 없다). 그래도 여기
        # 적어 두면 **백엔드 쪽에서** 라우트가 사라지거나 이름이 바뀔 때 이 테스트가
        # 잡는다 — studio-api는 지금까지 어느 스냅숏에도 없었다.
        "studio": _paths(studio_api),
    }


def test_openapi_paths_snapshot():
    current = _current()

    if os.environ.get("UPDATE_OPENAPI_SNAPSHOT") == "1":
        SNAPSHOT.write_text(
            json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    assert SNAPSHOT.exists(), (
        "스냅숏이 없습니다. UPDATE_OPENAPI_SNAPSHOT=1 pytest 로 생성하세요."
    )
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    diffs = []
    for unit in sorted(set(current) | set(snapshot)):
        now, then = current.get(unit, {}), snapshot.get(unit, {})
        added = sorted(set(now) - set(then))
        removed = sorted(set(then) - set(now))
        changed = sorted(p for p in set(now) & set(then) if now[p] != then[p])
        if added or removed or changed:
            diffs.append(
                f"  [{unit}] 추가 {added} / 삭제 {removed} / 메서드 변경 {changed}")

    assert current == snapshot, (
        "OpenAPI 경로가 스냅숏과 다릅니다.\n" + "\n".join(diffs) + "\n"
        "의도된 변경이면 UPDATE_OPENAPI_SNAPSHOT=1 pytest 로 재생성 후 "
        "프론트엔드 test/core/openapi_paths.json 에도 복사하세요."
    )

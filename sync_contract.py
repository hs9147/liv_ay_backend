#!/usr/bin/env python3
"""계약 스키마를 app/domains/studio/contract/ 로 벤더링한다.

studio의 scripts/sync-contract.mjs, runtime의 Tools~/sync-schema.py와 같은 규약이다:
복사본이 곧 고정된 산출물이고, 이 스크립트만이 그걸 바꾸며, 어느 버전에서 왔는지를
VERSION에 적는다.

스탬프가 그대로인데 내용이 달라진 경우는 거절한다 — 계약이 스키마를 바꾸면서 버전을
올리지 않았다는 뜻이고, 그걸 조용히 흡수하면 백엔드가 "무엇을 받아들이는가"에 대해
거짓말을 시작한다.

    python3 sync_contract.py ../liv_ay_contract
"""
import json
import pathlib
import shutil
import sys

DEST = pathlib.Path(__file__).resolve().parent / "app" / "domains" / "studio" / "contract"


def main() -> int:
    contract = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "../liv_ay_contract").resolve()
    schema_src = contract / "schema" / "game-definition.schema.json"
    if not schema_src.exists():
        print(f"no schema at {schema_src}", file=sys.stderr)
        return 2

    # 프롬프트용 예시. **완성된 정의 한두 개가 스키마 24KB보다 구조를 잘 가르친다** —
    # 룰북 변환기가 최상위 키 이름만 보고는 `turn`이 무엇인지 알아내지 못했다.
    #
    # 우물고누·오목처럼 흔한 전통 게임은 넣지 않는다. 변환기 검증에 그 룰북을 쓰는데,
    # 예시로 답을 미리 주면 무엇을 측정하는지 알 수 없게 된다.
    # **게임 유형을 골고루** 담는다. 여기 없는 유형은 모델이 있는 예시를 베낀다 —
    # 실측에서 카드 게임 룰북에 3×3 틱택토가, 투표 게임 룰북에 1×1 보드가 나왔다.
    # 보드 토폴로지도 마찬가지였다(squareGrid만 보여 주니 그래프 보드를 버렸다).
    #
    #   tic-tac-toe    격자 + 놓기          squareGrid
    #   fox-and-hounds 격자 + 이동          squareGrid
    #   pandemic-mini  그래프 + 협력        nodeGraph
    #   splendor-mini  자원·카드·시장       보드 없음
    #   mafia-mini     역할·투표            보드 없음
    EXAMPLES = [
        "tic-tac-toe", "fox-and-hounds", "pandemic-mini",
        "splendor-mini", "mafia-mini",
    ]

    version = json.loads((contract / "package.json").read_text(encoding="utf-8"))["version"]
    stamp = DEST / "VERSION"
    schema_dst = DEST / "schema" / "game-definition.schema.json"

    if stamp.exists() and stamp.read_text(encoding="utf-8").strip() == version:
        if schema_dst.read_text(encoding="utf-8") != schema_src.read_text(encoding="utf-8"):
            print(
                f"refusing to re-vendor: the stamp already says {version} but the schema differs.\n"
                "Bump liv_ay_contract's package.json first — consumers pin the coordinate, not the contents.",
                file=sys.stderr,
            )
            return 1

    schema_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(schema_src, schema_dst)

    examples_dst = DEST / "examples"
    shutil.rmtree(examples_dst, ignore_errors=True)
    examples_dst.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in EXAMPLES:
        src = contract / "fixtures" / name / "definition.json"
        if not src.exists():
            print(f"no fixture {name} at {src}", file=sys.stderr)
            return 2
        shutil.copyfile(src, examples_dst / f"{name}.json")
        copied.append(name)

    stamp.write_text(version + "\n", encoding="utf-8")
    print(f"vendored schema + {len(copied)} examples from liv_ay_contract@{version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

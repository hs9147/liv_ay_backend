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
    stamp.write_text(version + "\n", encoding="utf-8")
    print(f"vendored schema from liv_ay_contract@{version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

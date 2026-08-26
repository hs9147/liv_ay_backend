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

# 정의가 드러내는 축. 값이 아니라 **키의 존재**가 축을 말한다.
AXIS_KEYS = (
    "cards playerDecks initialHandSize resourceTypes supply market production "
    "playerRoles roleTeams kindVisibility handVisibility rngSeed actionDice diceSetup "
    "randomSetup phases rounds objectives initialState nodeEffects recall modules "
    "sequence auction ranks passHands royal mandatoryCapture actionPoints track "
    "questTeamSize maxRejections questFailTeams questOutcomeTeams"
).split()


def _features(d: dict) -> set:
    """이 정의가 실행하는 어휘. 프롬프트가 보여 줘야 하는 것들이다."""
    f = {f"board:{(d.get('board') or {}).get('type')}",
         f"turn:{(d.get('turn') or {}).get('mode')}"}
    for m in d.get("moves") or []:
        f.add(f"rule:{m.get('rule')}")
        for e in m.get("effects") or []:
            f.add(f"op:{e.get('op')}")
    for w in d.get("winConditions") or []:
        f.add(f"win:{w.get('primitive')}")
        f.add(f"out:{w.get('outcome')}")
        for o in w.get("of") or []:
            f.add(f"win:{o.get('primitive')}")
    for o in d.get("objectives") or []:
        f.add(f"obj:{o.get('primitive')}")
    f.update(f"key:{k}" for k in AXIS_KEYS if k in d)
    if len(d.get("players") or []) == 1:
        f.add("solo")
    return f


def _cover_set(contract: pathlib.Path) -> list:
    """어휘 전체를 덮는 최소 픽스처 집합 (그리디).

    같은 이득이면 **짧은 정의**를 고른다 — 프롬프트가 그만큼 짧아진다.
    최적해는 아니지만(집합 덮기는 NP-hard) 손으로 고른 목록과 달리 **빠뜨리지 않는다.**
    """
    fixtures = {}
    for folder in sorted((contract / "fixtures").iterdir()):
        src = folder / "definition.json"
        if src.is_file():
            text = src.read_text(encoding="utf-8")
            fixtures[folder.name] = (_features(json.loads(text)), len(text))

    universe = set().union(*(v[0] for v in fixtures.values())) if fixtures else set()
    chosen, covered = [], set()
    while covered != universe:
        name, (feats, _size) = max(
            fixtures.items(), key=lambda kv: (len(kv[1][0] - covered), -kv[1][1]))
        if not feats - covered:
            break
        chosen.append(name)
        covered |= feats
    return sorted(chosen)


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
    # 예시는 **계산해서 고른다.** 손으로 적은 목록은 계약이 픽스처를 늘릴 때
    # 따라가지 못하고, 그 자리에서 변환기가 조용히 나빠진다 — 실측에서 그랬다:
    # 격자 예시만 주었더니 카드 게임 룰북에 3×3 틱택토가, 투표 게임에 1×1 보드가
    # 나왔고, 카드·역할 예시를 넣었더니 이번엔 주사위 계열이 무너졌다.
    #
    # **룰북은 어느 축이든 들고 온다.** 그래서 어휘 전체를 덮는 최소 집합을 고른다.
    EXAMPLES = _cover_set(contract)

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

"""도서관 짓기·조립 CLI.

    # DB 없이 앞 3회만 시험하고 결과를 JSON으로 본다
    python -m app.domains.canon.cli build --content-id test --file sanguo.txt --max-chapters 3 \\
        --local out.json --pointer 3 --scene "유비가 관우·장비와 복숭아밭에서 의형제를 맺는다"

    # 실제 콘텐츠에 짓는다(GCS·Firestore·DB)
    python -m app.domains.canon.cli build --content-id <id> --file sanguo.txt
"""
import argparse
import asyncio
import json
from pathlib import Path

from app.domains.canon.assemble import assemble
from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import MemoryCanonStore


async def _main(a) -> None:
    text = Path(a.file).read_text(encoding="utf-8")
    if a.local:
        store = MemoryCanonStore()
        result = await CanonBuilder(store).build(a.content_id, text, max_chapters=a.max_chapters)
        dump = {"result": result, "tables": {t: [{k: v for k, v in r.items() if k != "embedding"} for r in rows]
                                            for t, rows in store.tables.items()}}
        if a.pointer:
            dump["assembled"] = await assemble(store, a.content_id, a.pointer, a.scene or "",
                                               budget=a.budget)
        Path(a.local).write_text(json.dumps(dump, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return
    from app.core.firebase import init_firebase
    from app.domains.canon.service import build_content
    init_firebase()
    print(json.dumps(await build_content(a.content_id, text, max_chapters=a.max_chapters),
                     ensure_ascii=False, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser(description="원작 도서관 짓기")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--content-id", required=True)
    b.add_argument("--file", required=True, help="원문 UTF-8 txt")
    b.add_argument("--max-chapters", type=int, help="앞 회만(시험용)")
    b.add_argument("--local", metavar="OUT_JSON", help="DB 없이 메모리에 짓고 결과를 JSON으로")
    b.add_argument("--pointer", type=int, help="--local일 때 이 회 시점으로 조립해 본다")
    b.add_argument("--scene", help="조립에 쓸 장면 글")
    b.add_argument("--budget", type=int, default=30_000)
    asyncio.run(_main(ap.parse_args()))


if __name__ == "__main__":
    main()

"""도서관 짓기·조립 CLI.

    # DB 없이 앞 3회만 시험하고 결과를 JSON으로 본다
    python -m app.domains.canon.cli build --content-id test --file sanguo.txt --max-chapters 3 \\
        --local out.json --pointer 3 --scene "유비가 관우·장비와 복숭아밭에서 의형제를 맺는다"

    # 실제 콘텐츠에 짓는다(GCS·Firestore·DB)
    python -m app.domains.canon.cli build --content-id <id> --file sanguo.txt

    # 원문만 올라와 있거나 실패한 콘텐츠를 전부 차례로 짓는다
    python -m app.domains.canon.cli build-all [--only <id> ...]

    # 이미 지은 도서관에 인물 노트·세계 노트만 채운다(없는 것만, 다시 짓지 않는다)
    python -m app.domains.canon.cli profiles [--only <id> ...]
"""
import argparse
import asyncio
import json
from pathlib import Path

from app.domains.canon.assemble import assemble
from app.domains.canon.build import CanonBuilder
from app.domains.canon.store import MemoryCanonStore


async def _build_all(a) -> None:
    from app.core.firebase import get_db, init_firebase
    from app.domains.canon.service import CanonContents, build_pending
    from app.domains.canon.store import get_canon_store
    init_firebase()
    store = get_canon_store()
    if store is None:
        raise RuntimeError("canon store is not configured (POSTGRES_DSN or SUPABASE_URL)")
    report = await build_pending(CanonContents(get_db(), store), only=a.only)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    print(f"ready {sum(r['status'] == 'ready' for r in report)} / failed {sum(r['status'] == 'failed' for r in report)}")


async def _profiles(a) -> None:
    import functools

    from app.core.firebase import get_db, init_firebase
    from app.domains.canon.build import default_llm
    from app.domains.canon.headings import build_headings
    from app.domains.canon.profile import build_profiles
    from app.domains.canon.service import download_source
    from app.domains.canon.store import get_canon_store
    from app.domains.canon.world import build_world
    init_firebase()
    db, store = get_db(), get_canon_store()
    if store is None:
        raise RuntimeError("canon store is not configured (POSTGRES_DSN or SUPABASE_URL)")
    docs = [(d.id, d.to_dict() or {}) for d in db.collection("contents_private").stream()]
    for cid, data in docs:
        if (a.only and cid not in a.only) or (data.get("canon") or {}).get("status") != "ready":
            continue
        pub = db.collection("contents_public").document(cid).get()
        adult = bool((pub.to_dict() or {}).get("is_adult")) if pub.exists else False
        llm = functools.partial(default_llm, is_adult=True) if adult else default_llm
        canon = data.get("canon") or {}
        if a.refresh_headings or not any(canon.get("chapter_titles") or []):
            chapters = sorted(await store.get("canon_chapters", cid), key=lambda c: c["chapter_no"])
            titles = await build_headings([(c["chapter_no"], c["summary"]) for c in chapters], llm)
            if any(titles):
                db.collection("contents_private").document(cid).set({"canon": {"chapter_titles": titles}}, merge=True)
            print(cid, f"chapter_titles={sum(1 for t in titles if t)}/{len(titles)}", flush=True)
        if a.headings_only:
            continue
        made = await build_profiles(store, cid, llm, only_missing=True)
        if (a.refresh_world or not canon.get("world")) and canon.get("source_url"):
            chapters = await store.get("canon_chapters", cid)
            world = await build_world(download_source(canon["source_url"]),
                                      [(c["chapter_no"], c["summary"]) for c in chapters],
                                      await store.get("canon_events", cid), llm)
            if world:
                db.collection("contents_private").document(cid).set({"canon": {"world": world}}, merge=True)
            print(cid, f"profiles={made}", f"world={'ok' if world else 'failed'}", flush=True)
        else:
            print(cid, f"profiles={made}", "world=kept", flush=True)


async def _main(a) -> None:
    if a.cmd == "build-all":
        return await _build_all(a)
    if a.cmd == "profiles":
        return await _profiles(a)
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
    ba = sub.add_parser("build-all", help="원문만 있거나 실패한 콘텐츠를 전부 짓는다")
    ba.add_argument("--only", nargs="+", help="이 콘텐츠만")
    pr = sub.add_parser("profiles", help="지은 도서관에 인물 노트·세계 노트·회 소제목을 채운다")
    pr.add_argument("--only", nargs="+", help="이 콘텐츠만")
    pr.add_argument("--refresh-world", action="store_true", help="세계 노트가 있어도 다시 쓴다")
    pr.add_argument("--headings-only", action="store_true", help="회 소제목만 채운다")
    pr.add_argument("--refresh-headings", action="store_true", help="회 소제목이 있어도 다시 짓는다")
    asyncio.run(_main(ap.parse_args()))


if __name__ == "__main__":
    main()

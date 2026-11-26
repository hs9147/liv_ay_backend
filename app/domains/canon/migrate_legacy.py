"""레거시 이관 — 기존 콘텐츠에서 원문(context)만 canon/{id}/source.txt로 옮긴다.

원문 말고는 아무것도 옮기지 않는다. characters·events·scenes·initial_relations 같은 예전
추출물은 새 도서관을 지으면 원문에서 다시 나온다. 원본 문서는 건드리지 않는다(복사만).
기본은 미리보기(dry run)이고, --apply를 줘야 실제로 올린다.

    python -m app.domains.canon.migrate_legacy            # 무엇을 옮길지 보기만
    python -m app.domains.canon.migrate_legacy --apply    # 올리고 canon.source_url을 남김
"""
import argparse
import logging

from app.shared.context_storage import download_context

logger = logging.getLogger(__name__)


def legacy_text(priv: dict) -> str:
    """원문: GCS에 있으면 그것, 아니면 문서에 직접 들어 있던 context."""
    return download_context(priv.get("context_storage_url") or "") or (priv.get("context") or "")


def migrate(db, upload, apply: bool = False) -> list[dict]:
    """db: Firestore 클라이언트, upload(content_id, text) -> gs:// URL. 반환: 콘텐츠별 결과."""
    report = []
    for doc in db.collection("contents_private").stream():
        priv = doc.to_dict() or {}
        if (priv.get("canon") or {}).get("source_url"):
            report.append({"content_id": doc.id, "action": "skip", "reason": "already has canon source"})
            continue
        text = legacy_text(priv)
        if not text.strip():
            report.append({"content_id": doc.id, "action": "skip", "reason": "no context"})
            continue
        row = {"content_id": doc.id, "action": "copy", "chars": len(text)}
        if apply:
            url = upload(doc.id, text)
            doc.reference.set({"canon": {"source_url": url, "status": "source_only"}}, merge=True)
            row["source_url"] = url
        report.append(row)
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="레거시 콘텐츠의 원문만 도서관 원천으로 옮긴다")
    ap.add_argument("--apply", action="store_true", help="실제로 올린다(기본은 미리보기)")
    a = ap.parse_args()
    from app.core.firebase import get_db, init_firebase
    from app.domains.canon.service import upload_source
    init_firebase()
    rows = migrate(get_db(), upload_source, apply=a.apply)
    for r in rows:
        print(r)
    copied = [r for r in rows if r["action"] == "copy"]
    print(f"{'copied' if a.apply else 'would copy'} {len(copied)}, skipped {len(rows) - len(copied)}")


if __name__ == "__main__":
    main()

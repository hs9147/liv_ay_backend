"""프로젝트 스냅샷 직렬화 — 버전·A-2 아카이브·export-snapshot 3용도 공용 (버전관리 확정안 §3).

에셋 바이너리는 포함하지 않는다 — asset 노드의 메타(GCS URL)만 담긴다.
"""
import json
from datetime import datetime

SNAPSHOT_SCHEMA = "studio-snapshot/v1"


def _jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def serialize_project(project: dict, nodes: list[dict]) -> dict:
    return {
        "schema": SNAPSHOT_SCHEMA,
        "project": _jsonable(project),
        "nodes": [_jsonable(n) for n in sorted(nodes, key=lambda n: (n.get("type") or "", n.get("order") or 0))],
    }


def snapshot_bytes(snapshot: dict) -> bytes:
    return json.dumps(snapshot, ensure_ascii=False).encode("utf-8")

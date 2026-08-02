"""보드게임 프로젝트 CRUD — `studio_boardgames` (boardgame-runtime-final §5).

에디터 초안 저장소다. definition(Game Definition JSON)은 **불투명하게 저장한다** —
깨진 초안도 저장돼야 하므로 서버는 스키마 검증을 하지 않는다. 린트는 에디터가
계약의 Loader로 실시간 수행하고, 실행 경계(런타임 Loader)가 다시 검증한다.
서버가 지키는 것은 소유권·동시 편집 충돌(base_updated_at, 409)·크기 상한뿐이다.
"""
import json
import logging
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError

logger = logging.getLogger(__name__)

MAX_GAMES_PER_USER = 200
MAX_DEFINITION_BYTES = 512_000  # 완전판 체스·장기 정의가 10KB 남짓 — 넉넉한 상한


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_game_id() -> str:
    return f"bg_{uuid.uuid4().hex[:12]}"


def _summary(game: dict) -> dict:
    """목록용 — definition 본문은 뺀다 (목록은 가벼워야 한다)."""
    return {k: v for k, v in game.items() if k != "definition"}


class StudioBoardgameService:
    def __init__(self, db: Client):
        self.db = db

    def _col(self):
        return self.db.collection("studio_boardgames")

    def _get_owned(self, uid: str, game_id: str) -> dict:
        doc = self._col().document(game_id).get()
        if not doc.exists:
            raise AppError("STUDIO_BOARDGAME_NOT_FOUND")
        data = doc.to_dict() or {}
        if data.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return data

    @staticmethod
    def _check_size(definition: dict) -> None:
        size = len(json.dumps(definition, ensure_ascii=False).encode("utf-8"))
        if size > MAX_DEFINITION_BYTES:
            raise AppError("STUDIO_BOARDGAME_TOO_LARGE", bytes=size, max_bytes=MAX_DEFINITION_BYTES)

    # ── CRUD ─────────────────────────────────────────────────

    def list_games(self, uid: str) -> list[dict]:
        q = self._col().where(filter=FieldFilter("owner_uid", "==", uid))
        games = [_summary(d.to_dict()) for d in q.stream()]
        games.sort(key=lambda g: g.get("updated_at") or g.get("created_at"), reverse=True)
        return games

    def create_game(self, uid: str, req) -> dict:
        existing = list(self._col().where(filter=FieldFilter("owner_uid", "==", uid)).stream())
        if len(existing) >= MAX_GAMES_PER_USER:
            raise AppError("STUDIO_BOARDGAME_LIMIT", max_games=MAX_GAMES_PER_USER)
        self._check_size(req.definition)
        now = _now()
        game = {
            "game_id": _new_game_id(),
            "owner_uid": uid,
            "name": req.name,
            "definition": req.definition,
            "created_at": now,
            "updated_at": now,
        }
        self._col().document(game["game_id"]).set(game)
        return game

    def get_game(self, uid: str, game_id: str) -> dict:
        return self._get_owned(uid, game_id)

    def update_game(self, uid: str, game_id: str, req) -> dict:
        game = self._get_owned(uid, game_id)
        stored = game.get("updated_at")
        if stored is not None and stored.replace(microsecond=0) != req.base_updated_at.replace(microsecond=0):
            raise AppError("STUDIO_BOARDGAME_CONFLICT", server_updated_at=stored.isoformat())
        updates: dict = {}
        if req.name is not None:
            updates["name"] = req.name
        if req.definition is not None:
            self._check_size(req.definition)
            updates["definition"] = req.definition
        if not updates:
            return game
        updates["updated_at"] = _now()
        self._col().document(game_id).update(updates)
        return self._get_owned(uid, game_id)

    def delete_game(self, uid: str, game_id: str) -> None:
        self._get_owned(uid, game_id)
        self._col().document(game_id).delete()

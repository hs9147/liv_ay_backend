"""공개 게임 평가 — 플레이한 사람이 매기고, 결과는 공개된다.

에디터의 자동 평가와 짝이지만 반대편이다. 자동 평가는 정의만 보고 계산할 수 있는
것(끝나는가, 분기가 몇인가)을 **작가에게만** 말한다 — 그건 서버에 오지도 않는다.
여기 있는 것은 계산할 수 없는 것, 특히 **재미**이고, 그건 플레이한 사람만 안다.

세 축은 총괄이 정한 그대로다: 재미 · 기능 · 난이도. 난이도를 자동 추정치와 합치지
않는 이유는 출처와 신뢰도가 다르기 때문이고, 애초에 자동 추정치는 공개되지 않으므로
합칠 수도 없다.

- **공개된 게임에만** 매긴다. 비공개 작업은 아무도 못 받았으므로 평가할 것이 없다.
- **작가는 자기 게임에 못 매긴다.** 자기 평점을 자기가 올릴 수 있으면 공개 평점이라는
  숫자가 아무 뜻도 없어진다.
- 한 사람당 한 번이고, 고쳐 쓸 수 있다. 고치면 집계에서 이전 값을 빼고 새 값을 넣는다.
"""
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.errors import AppError, AppPermissionError

logger = logging.getLogger(__name__)

RATINGS = "boardgame_ratings"
AXES = ("fun", "function", "difficulty")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _rating_id(game_id: str, uid: str) -> str:
    return f"{game_id}:{uid}"


def aggregate_of(game: dict) -> dict:
    """게임 문서에 얹힌 합계를 평균으로 편다. 표를 한 번도 안 받았으면 count 0."""
    count = int(game.get("rating_count") or 0)
    averages = {}
    for axis in AXES:
        total = float(game.get(f"rating_{axis}_sum") or 0)
        averages[axis] = round(total / count, 1) if count else None
    return {"count": count, **averages}


class BoardgameRatingService:
    def __init__(self, db: Client):
        self.db = db

    def _games(self):
        return self.db.collection("studio_boardgames")

    def rate(self, uid: str, game_id: str, scores: dict) -> dict:
        game_ref = self._games().document(game_id)
        snapshot = game_ref.get()
        if not snapshot.exists:
            raise AppError("STUDIO_BOARDGAME_NOT_FOUND")
        game = snapshot.to_dict() or {}

        if game.get("visibility") != "public":
            # 비공개 게임의 존재를 확인시켜 주지 않는다 — 읽기 쪽과 같은 판단이다.
            raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")
        if game.get("owner_uid") == uid:
            raise AppPermissionError("BOARDGAME_RATING_SELF")

        rating_ref = self.db.collection(RATINGS).document(_rating_id(game_id, uid))
        previous = rating_ref.get()
        old = (previous.to_dict() or {}) if previous.exists else None

        updates = {}
        for axis in AXES:
            total = float(game.get(f"rating_{axis}_sum") or 0)
            total += scores[axis] - (old[axis] if old else 0)
            updates[f"rating_{axis}_sum"] = total
        updates["rating_count"] = int(game.get("rating_count") or 0) + (0 if old else 1)

        rating_ref.set({
            "game_id": game_id,
            "uid": uid,
            **{axis: scores[axis] for axis in AXES},
            "rated_at": _now(),
        })
        game_ref.update(updates)
        logger.info("boardgame rated game_id=%s changed=%s", game_id, bool(old))

        return {"game_id": game_id, **{axis: scores[axis] for axis in AXES},
                "aggregate": aggregate_of({**game, **updates})}

    def read(self, uid: str, game_id: str) -> dict:
        """공개 집계 + 이 사람이 매긴 값(없으면 None)."""
        snapshot = self._games().document(game_id).get()
        game = (snapshot.to_dict() or {}) if snapshot.exists else {}
        if game.get("visibility") != "public":
            raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")

        mine = self.db.collection(RATINGS).document(_rating_id(game_id, uid)).get()
        return {
            "game_id": game_id,
            "aggregate": aggregate_of(game),
            "mine": {axis: (mine.to_dict() or {}).get(axis) for axis in AXES} if mine.exists else None,
        }

"""
멀티 플레이어 세션 핸들러.

/game/ 경로는 싱글 전용으로 전환됨 (POST /game/start 참조).
멀티 게임 로직은 PartyService(/multi/ 라우트)에서 처리한다.
이 클래스는 SessionManager 인터페이스 호환성을 위해 유지되며
실제로는 호출되지 않는다.
"""
import logging
import uuid
from typing import Optional

from google.cloud.firestore import Client, ArrayUnion

from app.models.game import PlayerAction, GameSession, SessionType

logger = logging.getLogger(__name__)


class MultiSessionHandler:
    def __init__(self, db: Client):
        self.db = db

    def _session_ref(self, session_id: str):
        return self.db.collection("gameSessions").document(session_id)

    def can_accept_action(self, session: GameSession, uid: str) -> bool:
        raise ValueError(
            "멀티 세션은 /multi/ 라우트를 사용해야 합니다. "
            "GameService를 통한 멀티 세션 행동은 지원되지 않습니다."
        )

    def resolve_action(
        self,
        session: GameSession,
        action: PlayerAction,
    ) -> PlayerAction:
        raise ValueError(
            "멀티 세션은 /multi/ 라우트를 사용해야 합니다. "
            "GameService를 통한 멀티 세션 행동은 지원되지 않습니다."
        )

    def build_session_doc_id(self, *_) -> str:
        return str(uuid.uuid4())

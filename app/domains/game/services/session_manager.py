"""
SessionManager — 싱글 플레이 행동 디스패처.

멀티 세션은 /multi/ 라우트의 PartyService에서 처리한다.
"""
import logging
from typing import Optional

from google.cloud.firestore import Client

from app.core.errors import AppError, AppPermissionError
from app.models.game import PlayerAction, GameSession, SessionType
from app.domains.game.modes.single.single_session_handler import SingleSessionHandler

logger = logging.getLogger(__name__)


class SessionManager:
    def __init__(self, db: Client):
        self.db = db
        self._single = SingleSessionHandler()

    def apply_action(
        self,
        session: GameSession,
        uid: str,
        action: PlayerAction,
    ) -> PlayerAction:
        """싱글 세션 행동을 SingleSessionHandler로 위임."""
        if session.session_type != SessionType.SINGLE:
            raise AppError("NOT_SINGLE_SESSION")

        if not self._single.can_accept_action(session, uid):
            raise AppPermissionError("NOT_YOUR_SESSION")

        return self._single.resolve_action(session, action)

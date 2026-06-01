"""
SessionManager — 통합 행동 디스패처.

싱글/멀티 공통 진입점:
    session_manager.apply_action(session, uid, action)

내부적으로 session_type에 따라 SingleSessionHandler 또는
MultiSessionHandler로 라우팅. 호출 측(GameService)은 절대
게임 모드로 분기하지 않는다.

반환값:
  - PlayerAction : 즉시 진행 가능한 최종 행동
  - None         : 멀티 - 다른 플레이어 제출 대기 중 (action 큐에 저장됨)
"""
import logging
from typing import Optional

from google.cloud.firestore import Client

from app.models.game import PlayerAction, GameSession, SessionType
from app.modes.single.single_session_handler import SingleSessionHandler
from app.modes.multi.multi_session_handler import MultiSessionHandler

logger = logging.getLogger(__name__)


class SessionManager:
    def __init__(self, db: Client):
        self.db = db
        self._single = SingleSessionHandler()
        self._multi = MultiSessionHandler(db)

    def apply_action(
        self,
        session: GameSession,
        uid: str,
        action: PlayerAction,
    ) -> Optional[PlayerAction]:
        """
        session_type에 따라 적절한 핸들러로 라우팅.
        반환값은 실제 실행할 최종 행동, 또는 None(대기 중).
        """
        if session.session_type == SessionType.SINGLE:
            handler = self._single
        else:
            handler = self._multi

        if not handler.can_accept_action(session, uid):
            raise PermissionError(
                f"User {uid} cannot act on session {session.session_id}"
            )

        return handler.resolve_action(session, action)

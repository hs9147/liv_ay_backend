"""
싱글 플레이어 세션 핸들러.

싱글 세션 전용 동작:
  - 충돌 해결 불필요 (플레이어 1명)
  - 시간 정지 가능 (플레이어 행동 시에만 틱 전진)
  - NPC 전용 슬롯 지원 (Phase 2)
  - 기존 {uid}_{content_id} 문서 ID 형식 유지
"""
from app.models.game import PlayerAction, GameSession, SessionType


class SingleSessionHandler:

    def can_accept_action(self, session: GameSession, uid: str) -> bool:
        """싱글: players[0] 만 행동 가능."""
        return (
            session.session_type == SessionType.SINGLE
            and uid in session.players
        )

    def resolve_action(
        self,
        session: GameSession,
        action: PlayerAction,
    ) -> PlayerAction:
        """싱글: 플레이어가 1명이므로 충돌 없이 그대로 반환."""
        return action

    def build_session_doc_id(self, uid: str, content_id: str) -> str:
        """기존 Firestore 문서 키 형식을 그대로 사용."""
        return f"{uid}_{content_id}"

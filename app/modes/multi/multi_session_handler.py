"""
멀티 플레이어 세션 핸들러 — Phase 1 스텁.

Phase 2 구현 예정:
  - 룸 관리 (모든 플레이어가 제출할 때까지 대기)
  - 동시 선택 충돌 해결 (action_queue 기반)
  - WebSocket 실시간 동기화
  - 틱 기반 시간 (서버 클럭으로 자동 전진, 정지 불가)
  - 플레이어별 크레딧 차감
"""
import uuid
from app.models.game import PlayerAction, GameSession


class MultiSessionHandler:

    def can_accept_action(self, session: GameSession, uid: str) -> bool:
        """멀티: uid가 등록된 플레이어이고 아직 제출하지 않았을 때 허용."""
        raise NotImplementedError("Multi-player 구현 예정 (Phase 2)")

    def resolve_action(
        self,
        session: GameSession,
        action: PlayerAction,
    ) -> PlayerAction:
        """
        멀티: 모든 플레이어가 제출하면 action_queue에서 충돌을 해결하고
        최종 행동을 반환. Phase 2에서 구현.
        """
        raise NotImplementedError("Multi-player 구현 예정 (Phase 2)")

    def build_session_doc_id(self, *_) -> str:
        """멀티 세션은 UUID 기반 문서 ID 사용."""
        return str(uuid.uuid4())

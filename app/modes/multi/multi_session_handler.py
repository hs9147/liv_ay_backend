"""
멀티 플레이어 세션 핸들러.

충돌 해결 정책 (contents_private.conflict_resolution):
  - host     : 호스트 제출 시 즉시 진행, 타 플레이어는 큐 대기
  - majority : 전원 제출 후 최다 득표 선택 (동점 시 호스트 우선)
  - first    : 첫 번째 제출이 즉시 확정, 이후 제출 거부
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
        if session.session_type != SessionType.MULTI:
            return False
        if uid not in session.players:
            return False
        policy = session.conflict_resolution
        if policy == "first":
            # 이미 누군가 제출했으면 (큐에 항목 있으면) 거부
            return len(session.action_queue) == 0
        # host / majority: 이미 이 uid가 제출했으면 거부
        submitted_uids = {a.uid for a in session.action_queue}
        return uid not in submitted_uids

    def resolve_action(
        self,
        session: GameSession,
        action: PlayerAction,
    ) -> Optional[PlayerAction]:
        """
        정책에 따라 행동을 해결한다.
        - 즉시 해결 가능하면 PlayerAction 반환 (큐 초기화 포함)
        - 아직 다른 플레이어를 기다려야 하면 None 반환
        """
        policy = session.conflict_resolution
        session_ref = self._session_ref(session.session_id)

        if policy == "first":
            # 첫 제출 즉시 확정, 큐 불필요
            session_ref.update({"action_queue": []})
            return action

        # 큐에 추가 (ArrayUnion으로 동시 제출 안전)
        session_ref.update({"action_queue": ArrayUnion([action.model_dump(mode="json")])})

        # 큐 재조회 (ArrayUnion 후 최신 상태 반영)
        updated = session_ref.get().to_dict() or {}
        queue_raw = updated.get("action_queue", [])
        queue = [PlayerAction.model_validate(a) for a in queue_raw]

        if policy == "host":
            host_actions = [a for a in queue if a.uid == session.host_uid]
            if not host_actions:
                logger.debug(f"[multi] host not yet submitted: session={session.session_id}")
                return None
            resolved = host_actions[-1]

        else:  # majority
            submitted_uids = {a.uid for a in queue}
            if not submitted_uids >= set(session.players):
                missing = set(session.players) - submitted_uids
                logger.debug(f"[multi] waiting for players: {missing}, session={session.session_id}")
                return None
            resolved = self._majority_resolve(queue, session.host_uid)

        # 해결 완료 → 큐 초기화
        session_ref.update({"action_queue": []})
        logger.info(
            f"[multi] resolved: policy={policy}, session={session.session_id}, "
            f"choice={resolved.choice_id}, custom={bool(resolved.custom_text)}"
        )
        return resolved

    def _majority_resolve(self, queue: list[PlayerAction], host_uid: str) -> PlayerAction:
        """최다 득표 선택. 동점이면 호스트 선택 우선."""
        votes: dict[tuple, list[PlayerAction]] = {}
        for a in queue:
            key = (a.choice_id, a.custom_text or "")
            votes.setdefault(key, []).append(a)

        max_count = max(len(v) for v in votes.values())
        winners = {k: v for k, v in votes.items() if len(v) == max_count}

        if len(winners) == 1:
            return next(iter(winners.values()))[0]

        # 동점: 호스트 선택 우선
        for a in queue:
            if a.uid == host_uid:
                key = (a.choice_id, a.custom_text or "")
                if key in winners:
                    return a

        # 호스트가 동점 그룹에 없으면 첫 제출 기준
        return queue[0]

    def build_session_doc_id(self, *_) -> str:
        return str(uuid.uuid4())

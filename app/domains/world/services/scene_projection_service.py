"""게임 세션의 현재 상태 → liv_ay_world `ScenePayload`.

`scene_intent_service`(상태 → 의도)와 `scene_payload_service`(의도 + 지역 → payload)를
잇는 얇은 층이다. Firestore를 읽는 유일한 자리이고, 두 순수 함수는 그대로 둔다.

**읽기 전용이다.** 턴을 진행시키지 않는다 — 진행은 `game_service`의 일이고 이미 있다.
여기는 "지금 이 세션의 세계가 어떤 모양인가"를 world가 물었을 때 답한다. 그래서
`layer2_state`도 `current_scene`도 쓰지 않고 읽기만 하며, 그 덕에 턴 루프와 겹치지 않는다.

**지역 목록은 호출자가 보낸다.** world의 존재 이유가 편집 가능성이라, 등록 시점에
지도를 받아 두면 지형을 고친 순간부터 낡는다 (`scene_payload_service` 참고).
"""
import logging

from app.core.errors import AppError
from app.domains.world.services.scene_intent_service import build_scene_intent
from app.domains.world.services.scene_payload_service import (
    build_scene_payload,
    choose_region,
)

logger = logging.getLogger(__name__)


class WorldSceneProjectionService:
    def __init__(self, db, vertex):
        self.db = db
        self.vertex = vertex

    async def project(self, session_id: str, uid: str, regions: list[dict]) -> dict:
        session = self._load_session(session_id, uid)
        layer2 = session.get("layer2_state") or {}
        scene = session.get("current_scene") or {}

        scene_id = scene.get("scene_id") or ""
        if not scene_id:
            # 첫 장면이 아직 안 만들어진 세션이다. 빈 payload를 지어내는 대신 말한다 —
            # world가 빈 장면을 적용하면 아무도 없는 방이 열린다.
            raise AppError("WORLD_SCENE_NOT_READY", sessionId=session_id)

        intent = build_scene_intent(
            scene_id=scene_id,
            # 배치 근거가 되는 서사 한 줄. 상황 묘사가 그것이다 — 지어내지 않는다.
            goal=scene.get("situation") or "",
            char_states=layer2.get("char_states") or {},
            world_state=layer2.get("world_state") or {},
            characters_on_scene=scene.get("characters_on_scene"),
            events=self._events(session.get("content_id") or ""),
        )
        region_id = await choose_region(self.vertex, intent["goal"], regions)
        return build_scene_payload(intent, region_id)

    def _load_session(self, session_id: str, uid: str) -> dict:
        doc = self.db.collection("gameSessions").document(session_id).get()
        if not doc.exists:
            raise AppError("WORLD_SESSION_NOT_FOUND", sessionId=session_id)
        data = doc.to_dict() or {}
        # 남의 세션 상태는 남의 서사다. players까지 보는 이유는 파티 세션에서 호스트가
        # 아닌 참가자도 자기 화면을 그려야 하기 때문이다.
        if uid != data.get("uid") and uid not in (data.get("players") or []):
            raise AppError("WORLD_SESSION_FORBIDDEN", sessionId=session_id)
        return data

    def _events(self, content_id: str) -> list[dict]:
        """사건 목록. 진행도를 정수 척도로 자를 때 상한이 필요하다."""
        if not content_id:
            return []
        doc = self.db.collection("contents_private").document(content_id).get()
        if not doc.exists:
            return []
        return (doc.to_dict() or {}).get("events") or []

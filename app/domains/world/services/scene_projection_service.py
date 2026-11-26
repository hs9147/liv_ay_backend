"""플레이 세션(`play_sessions`)의 현재 상태 → liv_ay_world `ScenePayload`.

`scene_intent_service`(상태 → 의도)와 `scene_payload_service`(의도 + 지역 → payload)를
잇는 얇은 층이다. Firestore를 읽는 유일한 자리이고, 두 순수 함수는 그대로 둔다.

**읽기 전용이다.** 턴을 진행시키지 않는다 — 진행은 플레이 엔진(`play/engine.py`)의 일이다.
여기는 "지금 이 세션의 세계가 어떤 모양인가"를 world가 물었을 때 답한다. 그래서
`states`도 `last_scene`도 쓰지 않고 읽기만 하며, 그 덕에 턴 루프와 겹치지 않는다.

**플레이 상태를 world 어휘로 옮긴다.** 플레이는 인물마다 희노애락 넷과 **주인공을 향한**
호의·악의·신뢰·두려움 넷을 든다. 관계의 상대는 요청한 사람의 주인공(원작 인물이면 그
character_id, 아니면 `protagonist`)이다. 원작 도서관에는 사건 진행도가 없어서 progress·flags는
보내지 않는다.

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
        scene = session.get("last_scene") or {}
        if not scene:
            # 첫 장면이 아직 안 만들어진 세션이다. 빈 payload를 지어내는 대신 말한다 —
            # world가 빈 장면을 적용하면 아무도 없는 방이 열린다.
            raise AppError("WORLD_SCENE_NOT_READY", sessionId=session_id)

        hero = ((session.get("players") or {}).get(uid) or {}).get("id") or "protagonist"
        intent = build_scene_intent(
            # 턴마다 장면이 하나다. 같은 턴을 다시 물으면 같은 장면이어야 한다.
            scene_id=f"{session_id}:{session.get('turn', 0)}",
            # 배치 근거가 되는 서사 한 줄. 장면 서술이 그것이다 — 지어내지 않는다.
            goal=scene.get("narration") or "",
            char_states={cid: _char_state(st, hero) for cid, st in (session.get("states") or {}).items()},
            world_state={},
            characters_on_scene=[{"character_id": cid} for cid in session.get("present") or []],
        )
        region_id = await choose_region(self.vertex, intent["goal"], regions)
        return build_scene_payload(intent, region_id)

    def _load_session(self, session_id: str, uid: str) -> dict:
        doc = self.db.collection("play_sessions").document(session_id).get()
        if not doc.exists:
            raise AppError("WORLD_SESSION_NOT_FOUND", sessionId=session_id)
        data = doc.to_dict() or {}
        # 남의 세션 상태는 남의 서사다. members 전원을 보는 이유는 함께하기에서 방장이
        # 아닌 참가자도 자기 화면을 그려야 하기 때문이다.
        if uid not in (data.get("members") or []):
            raise AppError("WORLD_SESSION_FORBIDDEN", sessionId=session_id)
        return data


_EMOTION_KO = {"joy": "희", "anger": "노", "sadness": "애", "pleasure": "락"}
_RELATION_KO = {"favor": "호의", "hostility": "악의", "trust": "신뢰", "fear": "두려움"}


def _char_state(state: dict, hero: str) -> dict:
    """플레이 상태 `{joy…, favor…}` → 의도 함수가 읽는 `{emotion, relationships}`."""
    return {
        "emotion": {ko: state[en] for en, ko in _EMOTION_KO.items() if en in state},
        "relationships": {hero: {ko: state[en] for en, ko in _RELATION_KO.items() if en in state}},
    }

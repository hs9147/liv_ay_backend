"""플레이 세션 저장 — Firestore `play_sessions`(문서) + `turns`(하위 컬렉션). 메모리 구현은 테스트용."""
import copy
from typing import Protocol

COLLECTION = "play_sessions"


class SessionRepo(Protocol):
    def create(self, session_id: str, data: dict) -> None: ...
    def get(self, session_id: str) -> dict | None: ...
    def save(self, session_id: str, data: dict) -> None: ...
    def save_if(self, session_id: str, data: dict, expected_turn: int) -> bool: ...
    def add_turn(self, session_id: str, turn: int, data: dict) -> None: ...
    def list_for_user(self, uid: str, limit: int = 50) -> list[dict]: ...
    def delete(self, session_id: str) -> None: ...


class FirestoreSessionRepo:
    def __init__(self, db, collection: str = COLLECTION, extra: dict | None = None):
        """extra: 저장할 때마다 덧붙일 칸(Studio 미리보기의 uid·expires_at 등)."""
        self.db, self.collection, self.extra = db, collection, extra or {}

    def _ref(self, session_id: str):
        return self.db.collection(self.collection).document(session_id)

    def create(self, session_id, data):
        self._ref(session_id).set({**data, **self.extra})

    def get(self, session_id):
        snap = self._ref(session_id).get()
        return {**snap.to_dict(), "session_id": snap.id} if snap.exists else None

    def save(self, session_id, data):
        self._ref(session_id).set({**data, **self.extra})

    def save_if(self, session_id, data, expected_turn):
        """함께하기에서 두 사람이 같은 턴을 동시에 내면 먼저 저장한 쪽만 남는다."""
        from google.cloud import firestore
        ref = self._ref(session_id)

        @firestore.transactional
        def _tx(tx):
            snap = ref.get(transaction=tx)
            if not snap.exists or (snap.to_dict() or {}).get("turn") != expected_turn:
                return False
            tx.set(ref, {**data, **self.extra})
            return True
        return _tx(self.db.transaction())

    def add_turn(self, session_id, turn, data):
        self._ref(session_id).collection("turns").document(f"{turn:05d}").set(data)

    def list_for_user(self, uid, limit=50):
        q = (self.db.collection(self.collection).where("members", "array_contains", uid)
             .order_by("updated_at", direction="DESCENDING").limit(limit))
        return [{**d.to_dict(), "session_id": d.id} for d in q.stream()]

    def delete(self, session_id):
        ref = self._ref(session_id)
        for t in ref.collection("turns").stream():
            t.reference.delete()
        ref.delete()


class MemorySessionRepo:
    def __init__(self):
        self.sessions: dict[str, dict] = {}
        self.turns: dict[str, dict[int, dict]] = {}

    def create(self, session_id, data):
        self.sessions[session_id] = copy.deepcopy(data)

    def get(self, session_id):
        s = self.sessions.get(session_id)
        return {**copy.deepcopy(s), "session_id": session_id} if s else None

    def save(self, session_id, data):
        self.sessions[session_id] = copy.deepcopy(data)

    def save_if(self, session_id, data, expected_turn):
        cur = self.sessions.get(session_id)
        if cur is None or cur.get("turn") != expected_turn:
            return False
        self.sessions[session_id] = copy.deepcopy(data)
        return True

    def add_turn(self, session_id, turn, data):
        self.turns.setdefault(session_id, {})[turn] = copy.deepcopy(data)

    def list_for_user(self, uid, limit=50):
        rows = [{**copy.deepcopy(s), "session_id": k} for k, s in self.sessions.items() if uid in s["members"]]
        return sorted(rows, key=lambda s: s["updated_at"], reverse=True)[:limit]

    def delete(self, session_id):
        self.sessions.pop(session_id, None)
        self.turns.pop(session_id, None)

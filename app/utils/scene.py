from google.cloud.firestore import Client
from app.core.errors import AppError

def fetch_session_scene(db: Client, session_id: str) -> tuple[dict, str, dict, dict]:
    doc = db.collection("gameSessions").document(session_id).get()
    if not doc.exists:
        raise AppError("SESSION_NOT_FOUND")
    data = doc.to_dict() or {}
    content_id = data.get("content_id", "")
    scene_data = data.get("display_scene") or data.get("current_scene") or {}
    layer2_state = data.get("layer2_state") or {}
    return scene_data, content_id, layer2_state, data

def fetch_multi_instance_scene(db: Client, instance_id: str, party_id: str, uid: str = "") -> tuple[dict, str, dict, dict]:
    from app.domains.game.services.party_service import _load_display_scene
    doc = db.collection("multiInstances").document(instance_id).get()
    if not doc.exists:
        raise AppError("ROOM_NOT_FOUND")
    data = doc.to_dict() or {}
    content_id = data.get("content_id", "")
    layer2_state = data.get("layer2_state") or {}
    party = (data.get("parties") or {}).get(party_id) or {}
    scene_data = (_load_display_scene(db, instance_id, uid) if uid else None) or party.get("current_scene") or {}
    return scene_data, content_id, layer2_state, data

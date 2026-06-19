"""멀티플레이 채팅 서비스 — 파티 채팅 + 1:1 DM"""
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

logger = logging.getLogger(__name__)

_COLLECTION = "multiInstances"
_CHAT_SUB = "messages"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ChatService:
    def __init__(self, db: Client):
        self.db = db

    def _room_ref(self, instance_id: str):
        return self.db.collection(_COLLECTION).document(instance_id)

    def _messages_ref(self, instance_id: str):
        return self._room_ref(instance_id).collection(_CHAT_SUB)

    def _get_room_data(self, instance_id: str) -> dict:
        doc = self._room_ref(instance_id).get()
        if not doc.exists:
            raise ValueError("Room not found")
        return doc.to_dict()

    # ── 파티 채팅 ─────────────────────────────────────────────

    def send_party_message(
        self, uid: str, instance_id: str, party_id: str, content: str
    ) -> dict:
        room = self._get_room_data(instance_id)
        parties = room.get("parties", {})
        if party_id not in parties:
            raise ValueError("Party not found")
        members = parties[party_id].get("members", {})
        if uid not in members:
            raise PermissionError("Not in this party")

        room_players = room.get("room_players", {})
        nickname = room_players.get(uid, {}).get("nickname", uid[:8])
        sender_character_name = members.get(uid, {}).get("character_name")

        msg_id = str(uuid.uuid4())[:12]
        now = _now()
        msg = {
            "message_id": msg_id,
            "sender_uid": uid,
            "sender_nickname": nickname,
            "sender_character_name": sender_character_name,
            "content": content,
            "type": "party",
            "party_id": party_id,
            "target_uid": None,
            "sent_at": now,
        }
        self._messages_ref(instance_id).document(msg_id).set(msg)
        self._room_ref(instance_id).update({"updated_at": now})
        return msg

    def get_party_messages(
        self, uid: str, instance_id: str, party_id: str,
        limit: int = 50, before_id: Optional[str] = None
    ) -> list[dict]:
        room = self._get_room_data(instance_id)
        parties = room.get("parties", {})
        if party_id not in parties:
            raise ValueError("Party not found")
        members = parties[party_id].get("members", {})
        if uid not in members:
            raise PermissionError("Not in this party")

        ref = self._messages_ref(instance_id)
        all_docs = (
            ref.where(filter=FieldFilter("type", "==", "party"))
            .where(filter=FieldFilter("party_id", "==", party_id))
            .get()
        )
        msgs = [d.to_dict() for d in all_docs]
        msgs.sort(key=lambda m: m.get("sent_at") or datetime.min.replace(tzinfo=timezone.utc))

        if before_id:
            idx = next((i for i, m in enumerate(msgs) if m.get("message_id") == before_id), None)
            if idx is not None:
                msgs = msgs[:idx]

        return msgs[-limit:]

    # ── 1:1 DM ───────────────────────────────────────────────

    def send_dm(
        self, uid: str, instance_id: str, target_uid: str, content: str
    ) -> dict:
        room = self._get_room_data(instance_id)
        room_players = room.get("room_players", {})
        if uid not in room_players:
            raise PermissionError("Not in this room")
        if target_uid not in room_players:
            raise ValueError("Target not in this room")

        nickname = room_players.get(uid, {}).get("nickname", uid[:8])

        sender_character_name = None
        parties = room.get("parties", {})
        for p in parties.values():
            p_members = p.get("members", {})
            if uid in p_members:
                sender_character_name = p_members[uid].get("character_name")
                break

        msg_id = str(uuid.uuid4())[:12]
        now = _now()
        msg = {
            "message_id": msg_id,
            "sender_uid": uid,
            "sender_nickname": nickname,
            "sender_character_name": sender_character_name,
            "content": content,
            "type": "dm",
            "party_id": None,
            "target_uid": target_uid,
            "sent_at": now,
        }
        self._messages_ref(instance_id).document(msg_id).set(msg)
        self._room_ref(instance_id).update({"updated_at": now})
        return msg

    def get_dm_messages(
        self, uid: str, instance_id: str, target_uid: str,
        limit: int = 50, before_id: Optional[str] = None
    ) -> list[dict]:
        room = self._get_room_data(instance_id)
        if uid not in room.get("room_players", {}):
            raise PermissionError("Not in this room")

        ref = self._messages_ref(instance_id)
        all_docs = ref.where(filter=FieldFilter("type", "==", "dm")).get()
        pair = {uid, target_uid}
        msgs = []
        for d in all_docs:
            data = d.to_dict()
            if {data.get("sender_uid"), data.get("target_uid")} == pair:
                msgs.append(data)
        msgs.sort(key=lambda m: m.get("sent_at") or datetime.min.replace(tzinfo=timezone.utc))
        return msgs[-limit:]

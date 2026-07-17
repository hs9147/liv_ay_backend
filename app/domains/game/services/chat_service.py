"""멀티플레이 채팅 서비스 — 파티 채팅 + 1:1 DM"""
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError, AppPermissionError
from app.domains.trust.services.report_service import assert_not_banned

logger = logging.getLogger(__name__)

_COLLECTION = "multiInstances"
_CHAT_SUB = "messages"
_READ_STATE_SUB = "read_state"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ChatService:
    def __init__(self, db: Client):
        self.db = db

    def _room_ref(self, instance_id: str):
        return self.db.collection(_COLLECTION).document(instance_id)

    def _messages_ref(self, instance_id: str):
        return self._room_ref(instance_id).collection(_CHAT_SUB)

    def _mark_read(self, uid: str, instance_id: str, channel: str) -> None:
        """이어하기 배지용: 채널(party/dm/media)의 마지막 확인 시각을 기록.

        room 문서가 아닌 read_state 서브컬렉션에 저장해 SSE 룸 스트림을 건드리지 않는다.
        """
        self._room_ref(instance_id).collection(_READ_STATE_SUB).document(uid).set(
            {channel: _now()}, merge=True
        )

    def mark_read(self, uid: str, instance_id: str, channel: str) -> None:
        """플레이 중 채팅/DM을 실시간으로 이미 확인했을 때, 목록 재조회 없이
        읽음 시각만 갱신하기 위한 공개 엔드포인트용 래퍼."""
        if channel not in ("party", "dm"):
            raise AppError("INVALID_CHANNEL")
        self._mark_read(uid, instance_id, channel)

    def _get_room_data(self, instance_id: str) -> dict:
        doc = self._room_ref(instance_id).get()
        if not doc.exists:
            raise AppError("ROOM_NOT_FOUND")
        return doc.to_dict()

    # ── 파티 채팅 ─────────────────────────────────────────────

    def send_party_message(
        self, uid: str, instance_id: str, party_id: str, content: str
    ) -> dict:
        assert_not_banned(self.db, uid)
        room = self._get_room_data(instance_id)
        parties = room.get("parties", {})
        if party_id not in parties:
            raise AppError("PARTY_NOT_FOUND")
        members = parties[party_id].get("members", {})
        if uid not in members:
            raise AppPermissionError("NOT_IN_THIS_PARTY")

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
            raise AppError("PARTY_NOT_FOUND")
        members = parties[party_id].get("members", {})
        if uid not in members:
            raise AppPermissionError("NOT_IN_THIS_PARTY")

        query = (
            self._messages_ref(instance_id)
            .where(filter=FieldFilter("type", "==", "party"))
            .where(filter=FieldFilter("party_id", "==", party_id))
            .order_by("sent_at", direction="DESCENDING")
        )
        if before_id:
            cursor_doc = self._messages_ref(instance_id).document(before_id).get()
            if cursor_doc.exists:
                query = query.start_after(cursor_doc)

        docs = query.limit(limit).get()
        self._mark_read(uid, instance_id, "party")
        return [d.to_dict() for d in reversed(list(docs))]

    # ── 1:1 DM ───────────────────────────────────────────────

    def send_dm(
        self, uid: str, instance_id: str, target_uid: str, content: str
    ) -> dict:
        assert_not_banned(self.db, uid)
        room = self._get_room_data(instance_id)
        room_players = room.get("room_players", {})
        if uid not in room_players:
            raise AppPermissionError("NOT_IN_THIS_ROOM")
        if target_uid not in room_players:
            raise AppError("TARGET_NOT_IN_ROOM")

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
            raise AppPermissionError("NOT_IN_THIS_ROOM")

        def _query(sender: str, receiver: str):
            q = (
                self._messages_ref(instance_id)
                .where(filter=FieldFilter("type", "==", "dm"))
                .where(filter=FieldFilter("sender_uid", "==", sender))
                .where(filter=FieldFilter("target_uid", "==", receiver))
                .order_by("sent_at", direction="DESCENDING")
                .limit(limit)
            )
            return [d.to_dict() for d in q.get()]

        msgs = _query(uid, target_uid) + _query(target_uid, uid)
        msgs.sort(key=lambda m: m.get("sent_at") or datetime.min.replace(tzinfo=timezone.utc))
        self._mark_read(uid, instance_id, "dm")
        return msgs[-limit:]

    # ── 파티 미디어 공유 ─────────────────────────────────────

    _MEDIA_SUB = "party_media"

    def _party_media_ref(self, instance_id: str):
        return self._room_ref(instance_id).collection(self._MEDIA_SUB)

    def share_party_media(
        self, uid: str, instance_id: str, party_id: str,
        url: str, media_type: str,
        thumbnail_url: str = "",
    ) -> dict:
        assert_not_banned(self.db, uid)
        room = self._get_room_data(instance_id)
        parties = room.get("parties", {})
        if party_id not in parties:
            raise AppError("PARTY_NOT_FOUND")
        members = parties[party_id].get("members", {})
        if uid not in members:
            raise AppPermissionError("NOT_IN_THIS_PARTY")

        room_players = room.get("room_players", {})
        nickname = room_players.get(uid, {}).get("nickname", uid[:8])

        media_id = str(uuid.uuid4())[:12]
        now = _now()
        doc = {
            "media_id": media_id,
            "party_id": party_id,
            "shared_by_uid": uid,
            "shared_by_nickname": nickname,
            "url": url,
            "thumbnail_url": thumbnail_url,
            "type": media_type,
            "shared_at": now,
        }
        self._party_media_ref(instance_id).document(media_id).set(doc)
        return doc

    def get_party_media(
        self, uid: str, instance_id: str, party_id: str,
        limit: int = 50,
    ) -> list[dict]:
        room = self._get_room_data(instance_id)
        parties = room.get("parties", {})
        if party_id not in parties:
            raise AppError("PARTY_NOT_FOUND")
        members = parties[party_id].get("members", {})
        if uid not in members:
            raise AppPermissionError("NOT_IN_THIS_PARTY")

        # where + order_by 복합 인덱스 의존을 피하기 위해 필터만 쿼리하고 메모리에서 정렬한다.
        docs = [
            d.to_dict()
            for d in self._party_media_ref(instance_id)
            .where(filter=FieldFilter("party_id", "==", party_id))
            .get()
        ]
        docs.sort(key=lambda m: (m.get("shared_at") is not None, m.get("shared_at")), reverse=True)
        self._mark_read(uid, instance_id, "media")
        return docs[:limit]

"""공유 VN 실행기 — 일반 플레이·발행 문서를 쓰지 않는 Studio 세션."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import uuid

from app.core.errors import AppError, AppPermissionError
from app.domains.game.services.game_service import GameService
from app.models.game import GameStartRequest, GameNextRequest
from app.models.monitor import RequestType
from app.shared.vn_preview import delete_preview_tree


class StudioPreviewGameService(GameService):
    session_collection = "studioVnSessions"

    def __init__(self, db, uid: str):
        super().__init__(db)
        self.preview_uid = uid

    def _draft_ref(self, content_id):
        return self.db.collection("studioVnDrafts").document(content_id)

    def _load_content(self, content_id):
        data = self._draft_ref(content_id).get().to_dict()
        if not data:
            raise AppError("STUDIO_PREVIEW_NOT_FOUND")
        if data.get("uid") != self.preview_uid:
            raise AppPermissionError("ACCESS_DENIED")
        if data["expires_at"] <= datetime.now(timezone.utc):
            raise AppError("STUDIO_PREVIEW_EXPIRED")
        return deepcopy(data["public"]), deepcopy(data["private"])

    def _update_play_stats(self, uid, content_id, is_new_session=False):
        # 저작 테스트는 흥행 지표·plays 컬렉션에 들어가지 않는다.
        pass

    def _record_play_turn(self, uid, mode):
        pass

    def _distribute_revenue(self, **kwargs):
        pass

    async def start_preview(self, work_id, public, private):
        uid = self.preview_uid
        # 재실행과 만료된 테스트를 정리해 초안·세션이 무한히 쌓이지 않게 한다.
        now = datetime.now(timezone.utc)
        for doc in self.db.collection(self.session_collection).where("uid", "==", uid).stream():
            data = doc.to_dict() or {}
            if data.get("studio_work_id") == work_id or data.get("expires_at", now) <= now:
                self.delete_preview(doc.id)
        content_id = "preview_" + uuid.uuid4().hex
        snapshot = {"uid": uid, "work_id": work_id, "public": public, "private": private,
                    "expires_at": now + timedelta(hours=24)}
        if len(json.dumps(snapshot, default=str, ensure_ascii=False).encode("utf-8")) > 400_000:
            raise AppError("STUDIO_NODE_TOO_LARGE")
        self._draft_ref(content_id).set(snapshot)
        try:
            # 일반 게임의 무료 도입과 달리 반복 저작 테스트도 AI 일일 한도를 쓴다.
            self.monitor.check_limit(uid, RequestType.GAME_NEXT)
            result = await super().start_game(uid, GameStartRequest(content_id=content_id, is_my_content=True))
            self.monitor.record_usage(uid, RequestType.GAME_NEXT)
            self._session_ref(result["session_id"]).update({
                "studio_work_id": work_id, "expires_at": snapshot["expires_at"],
            })
            return {**result, "work_id": work_id}
        except Exception:
            # 첫 장면 생성 실패에도 PROCESSING 세션을 남기지 않는다.
            for doc in self.db.collection(self.session_collection).where("content_id", "==", content_id).stream():
                self._delete_session_tree(doc.reference)
            self._draft_ref(content_id).delete()
            raise

    async def next_preview(self, session_id, choice_id=None, custom_text=None):
        self._owned_session(session_id)
        return await super().next_scene(self.preview_uid, GameNextRequest(
            session_id=session_id, choice_id=choice_id, custom_text=custom_text))

    def _owned_session(self, session_id):
        data = self._session_ref(session_id).get().to_dict()
        if not data:
            raise AppError("STUDIO_PREVIEW_NOT_FOUND")
        if data.get("uid") != self.preview_uid:
            raise AppPermissionError("ACCESS_DENIED")
        return data

    def _delete_session_tree(self, ref):
        delete_preview_tree(ref)

    def delete_preview(self, session_id):
        data = self._owned_session(session_id)
        self._delete_session_tree(self._session_ref(session_id))
        self._draft_ref(data["content_id"]).delete()

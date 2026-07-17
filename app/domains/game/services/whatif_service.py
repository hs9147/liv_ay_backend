"""What if / 속편 작성 서비스
- 미등록(draft/saved) 콘텐츠는 그 위에서, 등록·공개된 콘텐츠는 슬롯 확인 후
  복제본(draft)을 만들어 그 위에서 신규로 진행한다(원본 불변).
- 사건 재구성(보석1) → 스토리 재작성(보석2), 속편 작성(보석2).
- 보석 차감은 라우트의 credit_guard.charge가 담당. 여기선 AI 처리·저장만.
"""
import json
import logging
import re

from google.cloud.firestore import Client

from app.core.errors import AppError, AppPermissionError
from app.models.content import ContentStatus
from app.models.monitor import RequestType

logger = logging.getLogger(__name__)

_LOCKED_STATUSES = {ContentStatus.REGISTERED.value, ContentStatus.PUBLISHED.value}


class WhatIfService:
    def __init__(self, db: Client):
        self.db = db

    def _pub_ref(self, content_id: str):
        return self.db.collection("contents_public").document(content_id)

    def _priv_ref(self, content_id: str):
        return self.db.collection("contents_private").document(content_id)

    def _load_editable(self, uid: str, content_id: str) -> tuple[str, dict, dict]:
        """소유자 검증 후 (effective_content_id, pub_data, priv_data) 반환.
        등록·공개된 콘텐츠면 슬롯 확인 후 복제본(draft)을 만들어 그 id로 진행한다."""
        pub = self._pub_ref(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict()
        if pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        status = pub_data.get("status") or (
            ContentStatus.PUBLISHED.value if pub_data.get("is_published") else ContentStatus.SAVED.value
        )
        if status in _LOCKED_STATUSES or pub_data.get("is_registered"):
            # 등록/공개된 원본은 편집 불가 — 슬롯 확인 후 복제본(draft)에서 신규 진행
            from app.domains.content.services.content_service import ContentService
            dup = ContentService(self.db).duplicate_content(uid, content_id)
            content_id = dup["content_id"]
            pub_data = self._pub_ref(content_id).get().to_dict()
        priv = self._priv_ref(content_id).get()
        if not priv.exists:
            raise AppError("CONTENT_DATA_NOT_FOUND")
        return content_id, pub_data, priv.to_dict()

    # ── AI 헬퍼 ─────────────────────────────────────────────
    async def _ai_json(self, prompt: str) -> tuple[dict, float]:
        from app.core.config import get_settings
        from app.models.monitor import gemini_cost_krw
        from app.shared.vertex_ai_service import _ensure_genai_init

        client = _ensure_genai_init()
        if client is None:
            raise ImportError("google-genai client not available")
        response = await client.aio.models.generate_content(
            model=get_settings().vertex_ai_model, contents=prompt,
        )
        cost = gemini_cost_krw(getattr(response, "usage_metadata", None))
        match = re.search(r"\{.*\}", response.text, re.DOTALL)
        if not match:
            raise AppError("WHATIF_AI_PARSE_FAILED")
        return json.loads(match.group()), cost

    def _log(self, uid: str, content_id: str, cost: float):
        try:
            from app.shared.monitor_service import MonitorService
            mon = MonitorService(self.db)
            mon.record_usage(uid, RequestType.WHATIF, actual_cost_krw=cost)
            mon.log_request(uid, RequestType.WHATIF, success=True, content_id=content_id, actual_cost_krw=cost)
        except Exception as e:
            logger.warning(f"whatif usage log failed: {e}")

    @staticmethod
    def _lang(pub_data: dict) -> str:
        return (pub_data.get("game_language") or "ko")

    # ── 1. 사건 재구성 (보석 1) ─────────────────────────────
    async def rebuild_events(self, uid: str, content_id: str, change_request: str) -> dict:
        content_id, pub_data, priv_data = self._load_editable(uid, content_id)
        events = priv_data.get("events", [])
        event_lines = "\n".join(
            f"- {e.get('event_id')}: {e.get('name','')} — {e.get('description','') or e.get('summary','')}"
            for e in events
        ) or "(none)"

        prompt = (
            "You are revising the event structure of an interactive story based on a "
            "setting change requested by the author. Decide which existing events should "
            "be modified, which should be removed because they no longer fit, and which new "
            "events should be created.\n\n"
            f"[Synopsis]\n{pub_data.get('synopsis','')}\n\n"
            f"[Setting change]\n{change_request}\n\n"
            f"[Existing events]\n{event_lines}\n\n"
            f"Write names/descriptions in language code '{self._lang(pub_data)}'.\n"
            "Respond only as JSON:\n"
            '{"modified_events": [{"event_id": "<id>", "name": "<new name>", "description": "<new desc>"}], '
            '"removed_event_ids": ["<id>"], '
            '"new_events": [{"name": "<name>", "description": "<desc>"}]}'
        )
        result, cost = await self._ai_json(prompt)

        modified = {m.get("event_id"): m for m in result.get("modified_events", []) if m.get("event_id")}
        removed = set(result.get("removed_event_ids", []))

        new_events_list = []
        removed_names, modified_names = [], []
        for e in events:
            eid = e.get("event_id")
            if eid in removed:
                removed_names.append(e.get("name", eid))
                continue
            if eid in modified:
                m = modified[eid]
                e = {**e, "name": m.get("name", e.get("name", "")), "description": m.get("description", e.get("description", ""))}
                modified_names.append(e["name"])
            new_events_list.append(e)

        added_names = []
        base_n = len(events)
        for i, ne in enumerate(result.get("new_events", []), start=1):
            eid = f"whatif_ev_{base_n + i}"
            new_events_list.append({
                "event_id": eid,
                "name": str(ne.get("name", ""))[:80],
                "description": str(ne.get("description", ""))[:400],
                "priority": 2,
                "triggers": {},
                "allow_repeat": False,
                "scene_ids": [],
                "scene_stages": {},
                "stage_range": [],
            })
            added_names.append(ne.get("name", eid))

        # 삭제된 사건에 묶인 장면 메타 제거 + scene_chunks 문서 삭제
        scenes = priv_data.get("scenes", [])
        kept_scenes = [s for s in scenes if s.get("event_id") not in removed]
        removed_scene_ids = [s.get("scene_id") for s in scenes if s.get("event_id") in removed]
        self._delete_scene_chunks(content_id, removed_scene_ids)

        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        self._priv_ref(content_id).update({
            "events": new_events_list,
            "scenes": kept_scenes,
            "whatif_draft": {
                "change_request": change_request,
                "summary": {"modified": modified_names, "removed": removed_names, "added": added_names},
                "applied_at": now,
            },
            "updated_at": now,
        })
        self._log(uid, content_id, cost)
        return {"content_id": content_id, "modified": modified_names, "removed": removed_names, "added": added_names}

    # ── 2. 스토리 재작성 (보석 2) ───────────────────────────
    async def rewrite_story(self, uid: str, content_id: str) -> dict:
        content_id, pub_data, priv_data = self._load_editable(uid, content_id)
        if not priv_data.get("whatif_draft"):
            raise AppError("WHATIF_DRAFT_REQUIRED")

        scenes = priv_data.get("scenes", [])
        scene_lines = "\n".join(
            f"- {s.get('scene_id')}: {s.get('summary','')}" for s in scenes if s.get("summary")
        ) or "(none)"
        change_request = (priv_data.get("whatif_draft") or {}).get("change_request", "")

        prompt = (
            "The author changed the setting of an interactive story and revised its events. "
            "Rewrite the synopsis and each kept scene's summary so they are consistent with "
            "the new setting. Keep the same scene ids.\n\n"
            f"[New synopsis basis]\n{pub_data.get('synopsis','')}\n\n"
            f"[Setting change]\n{change_request}\n\n"
            f"[Kept scenes (id: summary)]\n{scene_lines}\n\n"
            f"Write in language code '{self._lang(pub_data)}'.\n"
            'Respond only as JSON: {"synopsis": "<rewritten synopsis>", '
            '"scene_summaries": {"<scene_id>": "<rewritten summary>"}}'
        )
        result, cost = await self._ai_json(prompt)

        new_synopsis = str(result.get("synopsis", "") or pub_data.get("synopsis", ""))
        summary_map = result.get("scene_summaries", {}) or {}
        updated = 0
        new_scenes = []
        for s in scenes:
            sid = s.get("scene_id")
            if sid in summary_map:
                s = {**s, "summary": str(summary_map[sid])[:500]}
                updated += 1
            new_scenes.append(s)

        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        self._priv_ref(content_id).update({"scenes": new_scenes, "updated_at": now})
        self._pub_ref(content_id).update({"synopsis": new_synopsis, "updated_at": now})
        self._log(uid, content_id, cost)
        return {"content_id": content_id, "synopsis_rewritten": True, "scenes_rewritten": updated}

    # ── 3. 속편 작성 (보석 2) ───────────────────────────────
    async def write_sequel(self, uid: str, content_id: str, sequel_request: str) -> dict:
        content_id, pub_data, priv_data = self._load_editable(uid, content_id)
        characters = priv_data.get("characters", [])
        char_lines = "\n".join(
            f"- {(c.get('static') or {}).get('name','?')}: {(c.get('static') or {}).get('personality','')}"
            for c in characters
        ) or "(none)"
        event_lines = "\n".join(
            f"- {e.get('name','')}: {e.get('description','') or e.get('summary','')}"
            for e in priv_data.get("events", [])
        ) or "(none)"

        prompt = (
            "Write a SEQUEL to the interactive story below. The sequel continues from the "
            "previous story, carrying over the same characters, and reflects the author's "
            "requested changes/continuation. Produce a fresh synopsis, the continued story "
            "text, and a new set of events.\n\n"
            f"[Previous synopsis]\n{pub_data.get('synopsis','')}\n\n"
            f"[Previous events (with endings)]\n{event_lines}\n\n"
            f"[Characters carried over]\n{char_lines}\n\n"
            f"[Sequel request]\n{sequel_request}\n\n"
            f"Write in language code '{self._lang(pub_data)}'.\n"
            "Respond only as JSON:\n"
            '{"synopsis": "<sequel synopsis>", "story_text": "<continued story prose>", '
            '"events": [{"name": "<name>", "description": "<desc>"}]}'
        )
        result, cost = await self._ai_json(prompt)

        new_events = []
        for i, ne in enumerate(result.get("events", []), start=1):
            new_events.append({
                "event_id": f"sequel_ev_{i}",
                "name": str(ne.get("name", ""))[:80],
                "description": str(ne.get("description", ""))[:400],
                "priority": 2,
                "triggers": {},
                "allow_repeat": False,
                "scene_ids": [],
                "scene_stages": {},
                "stage_range": [],
            })

        story_text = str(result.get("story_text", ""))
        new_synopsis = str(result.get("synopsis", "") or pub_data.get("synopsis", ""))

        # 속편 원문을 Storage에 업로드해 context_storage_url 교체 (기존 장면은 비움)
        from app.domains.content.services.content_service import ContentService
        cs = ContentService(self.db)
        ctx_url = cs._upload_context_to_storage(
            f"contents/{uid}/{content_id}/context.txt", story_text
        )

        # 기존 장면 chunk 삭제
        self._delete_scene_chunks(content_id, [s.get("scene_id") for s in priv_data.get("scenes", [])])

        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        self._priv_ref(content_id).update({
            "events": new_events,
            "scenes": [],
            "context_storage_url": ctx_url,
            "updated_at": now,
        })
        self._pub_ref(content_id).update({"synopsis": new_synopsis, "updated_at": now})
        self._log(uid, content_id, cost)
        return {
            "content_id": content_id,
            "synopsis_updated": True,
            "events_created": len(new_events),
            "message": "속편 초안이 작성되었습니다. 장면 구조는 '구조 추출'로 보강할 수 있습니다.",
        }

    def _delete_scene_chunks(self, content_id: str, scene_ids: list) -> None:
        if not scene_ids:
            return
        col = self.db.collection("scene_chunks").document(content_id).collection("scenes")
        batch = self.db.batch()
        for sid in scene_ids:
            if sid:
                batch.delete(col.document(sid))
        batch.commit()

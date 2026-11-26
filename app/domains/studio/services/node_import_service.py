"""이관 — 앱에서 만든 콘텐츠(원문 + 원작 도서관)를 노드 그래프로 되돌린다 (결정 5).

발행의 역방향이다. 발행이 노드 → `contents_*`라면 여기는 `contents_*` → 노드이고,
마지막에 A-4 마커를 세워 **편집 원본이 하나가 되게** 한다. 이관 뒤 그 작품의 앱 편집
경로는 403이고, 고치는 곳은 Studio 하나다.

도서관에서 되돌린다: 원문 첫 회 앞머리 → world.lore_text, 회 → scene(그 회에 나온 인물 참조),
인물 카드 → character(이름·소개·별칭·소속), 사건 → event(그 회의 scene 참조).
도서관이 다 지어지지 않은 콘텐츠는 이관하지 않는다(CANON_NOT_READY).
없는 것을 있는 척 복원하지 않는다. 빈 자리는 빈 자리로 둔다.
"""
import logging

from google.cloud.firestore import Client

from app.core.errors import AppError, AppPermissionError
from app.shared.context_storage import download_context
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeCreateRequest

logger = logging.getLogger(__name__)

class StudioNodeImportService:
    def __init__(self, db: Client, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)

    def candidates(self, uid: str) -> list[dict]:
        """이관할 수 있는 것들 — 내 작품 중 아직 Studio가 맡지 않은 것.

        앱의 `/content/me/list`와 같은 컬렉션을 읽지만 **같은 질문이 아니다.** 저쪽은
        창작 허브의 목록(등급 한도·번역·평가 점수)이고 여기는 "무엇을 이관할 수 있나"다.
        내보내는 것도 고르는 데 필요한 네 가지뿐이다. 앱 목록을 그대로 쓰지 못하는
        이유는 CORS 분리(AD6) — Studio 웹은 studio-api만 부른다.

        이미 맡은 것도 **숨기지 않고 표시한다.** 목록에서 사라지면 작가는 자기 작품이
        어디 갔는지 알 수 없다.
        """
        from google.cloud.firestore_v1.base_query import FieldFilter

        docs = (self.db.collection("contents_public")
                .where(filter=FieldFilter("author_uid", "==", uid))
                .stream())
        items = []
        for doc in docs:
            d = doc.to_dict() or {}
            if d.get("is_deleted"):
                continue
            items.append({
                "content_id": d.get("content_id") or doc.id,
                "title": d.get("title", ""),
                "is_adult": bool(d.get("is_adult")),
                "managed_by_studio": bool(d.get("managed_by_studio")),
            })
        items.sort(key=lambda i: i["title"])
        return items

    async def import_content(self, uid: str, content_id: str, store=None) -> dict:
        pub = self.db.collection("contents_public").document(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict() or {}
        if pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if pub_data.get("managed_by_studio"):
            raise AppError("STUDIO_ALREADY_MANAGED")

        priv = self.db.collection("contents_private").document(content_id).get()
        canon = ((priv.to_dict() or {}) if priv.exists else {}).get("canon") or {}
        if canon.get("status") != "ready":
            raise AppError("CANON_NOT_READY", status=canon.get("status") or "missing")
        if store is None:
            from app.domains.canon.store import get_canon_store
            store = get_canon_store()
        library = {t: await store.get(t, content_id)
                   for t in ("canon_chapters", "canon_characters", "canon_appearances", "canon_events")}
        created = self._build_nodes(uid, pub_data, download_context(canon.get("source_url", "")), library)
        work_id = created["work"]

        # A-4 마커 + 이 Work가 그 콘텐츠를 맡았다는 사실. 발행 이력에 넣는 이유는
        # **재발행이 같은 content_id를 고치게** 하기 위해서다 — 이관은 새 작품을 만드는
        # 일이 아니라 기존 작품의 편집 원본을 옮기는 일이다.
        self.db.collection("contents_public").document(content_id).update(
            {"managed_by_studio": True})
        self.graph._ref(work_id).update({"studio": {"published": [
            {"content_id": content_id, "publish_no": 0, "imported": True}]}})
        # 경계 스냅샷 (결정 7) — import는 버전을 남기는 다섯 사건 중 하나다. 이관 직후
        # 상태를 얼려 두면 작가가 손대기 전으로 돌아갈 수 있다.
        self.graph.create_version(uid, work_id, "import")

        logger.info(f"Content imported to studio: {content_id} → work {work_id} by {uid}")
        return {"work_node_id": work_id, "content_id": content_id,
                "created": {k: len(v) if isinstance(v, list) else 1 for k, v in created.items()}}

    def _build_nodes(self, uid: str, pub: dict, source: str, library: dict) -> dict:
        create = lambda **kw: self.graph.create_node(  # noqa: E731
            uid, StudioGraphNodeCreateRequest(**kw))["node_id"]

        # ── 인물 ── 카드 순서는 비중순
        cards = sorted(library["canon_characters"], key=lambda c: (-c["appearances"], c["first_chapter"]))
        card_to_node = {c["character_id"]: create(type="character", data={
            "name": c["name"], "is_protagonist": False, "behavioral": {},
            "static": {"name": c["name"], "intro": c["description"], "titles": c["aliases"], "job": c["faction"]},
        }) for c in cards}

        # ── 세계관 ── 첫 회 제목 줄 앞의 글이 lore다(도서관은 그 글을 첫 회에 붙여 둔다)
        chapters = sorted(library["canon_chapters"], key=lambda c: c["chapter_no"])
        lore = ""
        if chapters:
            first = chapters[0]
            head = source.find(first["title"], first["start_pos"], first["end_pos"])
            if head > first["start_pos"]:
                lore = source[first["start_pos"]:head]
                chapters[0] = {**first, "start_pos": head}
        world_id = create(type="world", data={"name": pub.get("title", ""), "lore_text": lore.strip()})

        # ── 씬 ── 회 하나가 씬 하나. 제목 줄('제N회 …')은 제목으로, 본문은 그 아래
        by_chapter: dict[int, list[str]] = {}
        for a in library["canon_appearances"]:
            if a["character_id"] in card_to_node:
                by_chapter.setdefault(a["chapter_no"], []).append(card_to_node[a["character_id"]])
        scene_ids, chapter_scene = [], {}
        for order, ch in enumerate(chapters):
            body = source[ch["start_pos"]:ch["end_pos"]].strip()
            head, _, rest = body.partition("\n")
            is_heading = head.strip() == ch["title"].strip()
            title = ch["title"].split(" ", 1)[1].strip() if is_heading and " " in ch["title"].strip() else ""
            node_id = create(type="scene", order=order, data={
                "title": title, "text": rest.strip() if is_heading else body,
                "summary": ch["summary"], "character_refs": by_chapter.get(ch["chapter_no"], [])})
            scene_ids.append(node_id)
            chapter_scene[ch["chapter_no"]] = node_id

        # ── 사건 ── 그 회의 씬을 가리킨다
        event_ids = [create(type="event", data={
            "name": e["summary"][:40], "description": e["summary"], "priority": 1,
            "scene_refs": [chapter_scene[e["chapter_no"]]] if e["chapter_no"] in chapter_scene else [],
        }) for e in sorted(library["canon_events"], key=lambda e: (e["chapter_no"], e["event_no"]))]

        char_ids = list(card_to_node.values())
        work_id = create(type="work", data={
            "kind": "vn", "title": pub.get("title", ""), "synopsis": pub.get("synopsis", ""),
            "is_adult": bool(pub.get("is_adult")),
            "refs": [{"node_id": n} for n in [world_id] + char_ids + scene_ids + event_ids]})

        return {"work": work_id, "world": [world_id], "character": char_ids,
                "scene": scene_ids, "event": event_ids}

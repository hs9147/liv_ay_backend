"""이관 — 앱에서 만든 기존 콘텐츠를 노드 그래프로 되돌린다 (결정 5).

발행의 역방향이다. 발행이 노드 → `contents_*`라면 여기는 `contents_*` → 노드이고,
마지막에 A-4 마커를 세워 **편집 원본이 하나가 되게** 한다. 이관 뒤 그 작품의 앱 편집
경로는 403이고, 고치는 곳은 Studio 하나다.

되돌아오지 않는 것이 있다 — 발행이 버리는 것들이다:

- **에셋 노드.** 발행은 asset 노드의 URL을 발행물로 복제한다. 역으로는 URL만 남아 있어
  인물의 `static.base_image_url`에 그대로 둔다. 다시 발행해도 그 URL이 그대로 간다.
- **씬 제목·용어집·인물 변수 이력.** 발행 페이로드에 자리가 없다. 관계만 최초 상태로
  복원한다(`initial_relations` → 인물의 첫 변수 델타).
- **평가·수익·정산.** 발행물 쪽 것이고 저작 원본과 무관하다.

없는 것을 있는 척 복원하지 않는다. 빈 자리는 빈 자리로 둔다.
"""
import logging

from google.cloud.firestore import Client

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest

logger = logging.getLogger(__name__)

_MULTIPLAYER_FIELDS = (
    "max_players", "game_mode", "conflict_resolution", "turn_time_limit",
    "timeout_change", "game_rules", "allow_late_join", "party_size_limit",
    "allow_party_change", "individual_activity_allowed", "temp_solo_allowed",
    "character_selection", "character_selection_public",
)


def _download_context(url: str) -> str:
    """발행물의 본문은 Firestore가 아니라 GCS에 있다(`context_storage_url`).

    실패하면 빈 문자열이다 — 본문 없는 씬으로 이관되고, 그 편이 이관 자체를 막는 것보다
    낫다. 작가는 씬이 비어 있는 것을 보고 알 수 있다."""
    if not url.startswith("gs://"):
        return ""
    try:
        from google.cloud import storage
        bucket_name, _, blob_path = url[5:].partition("/")
        if not blob_path:
            return ""
        return storage.Client().bucket(bucket_name).blob(blob_path).download_as_text(
            encoding="utf-8")
    except Exception as e:  # 네트워크·권한 — 이관을 세우지 않는다
        logger.warning(f"Studio import: context download failed ({url}): {e}")
        return ""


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

    def import_content(self, uid: str, content_id: str) -> dict:
        pub = self.db.collection("contents_public").document(content_id).get()
        if not pub.exists:
            raise AppError("CONTENT_NOT_FOUND")
        pub_data = pub.to_dict() or {}
        if pub_data.get("author_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if pub_data.get("managed_by_studio"):
            raise AppError("STUDIO_ALREADY_MANAGED")

        priv = self.db.collection("contents_private").document(content_id).get()
        priv_data = (priv.to_dict() or {}) if priv.exists else {}
        context = _download_context(priv_data.get("context_storage_url", ""))

        created = self._build_nodes(uid, pub_data, priv_data, context)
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

    def _build_nodes(self, uid: str, pub: dict, priv: dict, context: str) -> dict:
        create = lambda **kw: self.graph.create_node(  # noqa: E731
            uid, StudioGraphNodeCreateRequest(**kw))["node_id"]

        # ── 인물 ── 이름은 관계·씬 참조가 쓰는 열쇠라 같이 들고 다닌다.
        char_ids, name_to_node = [], {}
        for c in priv.get("characters") or []:
            static = dict(c.get("static") or {})
            node_id = create(type="character", data={
                "name": static.get("name", ""), "static": static,
                "behavioral": dict(c.get("behavioral") or {}),
                "is_protagonist": bool(c.get("is_protagonist"))})
            char_ids.append(node_id)
            if static.get("name"):
                name_to_node[static["name"]] = node_id

        # 최초 관계 → 인물의 첫 변수 델타 (발행이 만든 initial_relations의 역방향, v3.0 §2.2)
        by_source: dict[str, dict] = {}
        for rel in priv.get("initial_relations") or []:
            a, b = name_to_node.get(rel.get("char_a")), name_to_node.get(rel.get("char_b"))
            if a and b:
                by_source.setdefault(a, {})[b] = {
                    k: rel.get(k, 0) for k in ("affection", "hostility", "trust", "fear")}
        for node_id, relationships in by_source.items():
            node = self.graph.get_node(uid, node_id)
            self.graph.update_node(uid, node_id, StudioGraphNodeUpdateRequest(
                base_updated_at=node["updated_at"],
                data={"variables": [{"order": 0, "delta": {"relationships": relationships}}]}))

        # ── 세계관 ── 본문에서 씬을 뺀 앞머리가 lore다(발행이 붙인 순서 그대로).
        background = priv.get("background") or {}
        scenes = priv.get("scenes") or []
        lore_end = min((s.get("offset", 0) for s in scenes), default=len(context))
        world_id = create(type="world", data={
            "name": pub.get("title", ""),
            "era": background.get("era", ""),
            "time_of_day": background.get("time_of_day", ""),
            "special": background.get("special", ""),
            "description": background.get("description", ""),
            "lore_text": context[:lore_end].strip()})

        # ── 씬 ── 본문은 offset/size로 잘라 온다. 이벤트 참조는 이벤트를 만든 뒤에 잇는다.
        scene_ids, old_scene_to_node = [], {}
        for order, s in enumerate(scenes):
            offset, size = s.get("offset", 0), s.get("size", 0)
            node_id = create(type="scene", order=order, data={
                "title": "",
                "text": context[offset:offset + size] if size else "",
                "summary": s.get("summary", ""),
                "character_refs": [name_to_node[n] for n in (s.get("canonical_characters") or [])
                                   if n in name_to_node],
                "event_stage_labels": s.get("event_stage_labels") or []})
            scene_ids.append(node_id)
            old_scene_to_node[s.get("scene_id")] = node_id

        # ── 사건 ── 씬 참조를 새 node_id로 옮긴다. 옛 id를 그대로 두면 아무 데도 안 닿는다.
        event_ids, old_event_to_node = [], {}
        for e in priv.get("events") or []:
            node_id = create(type="event", data={
                "name": e.get("name", ""), "description": e.get("description", ""),
                "triggers": e.get("triggers") or {}, "priority": e.get("priority", 1),
                "allow_repeat": bool(e.get("allow_repeat")),
                "stage_range": e.get("stage_range") or [],
                "scene_refs": [old_scene_to_node[sid] for sid in (e.get("scene_ids") or [])
                               if sid in old_scene_to_node]})
            event_ids.append(node_id)
            old_event_to_node[e.get("event_id")] = node_id

        for s, node_id in zip(scenes, scene_ids):
            target = old_event_to_node.get(s.get("event_id"))
            if target:
                node = self.graph.get_node(uid, node_id)
                self.graph.update_node(uid, node_id, StudioGraphNodeUpdateRequest(
                    base_updated_at=node["updated_at"], data={"event_ref": target}))

        # ── Work ── 발행 설정은 발행이 읽는 자리 그대로 되돌려 둔다.
        work_id = create(type="work", data={
            "kind": "vn", "title": pub.get("title", ""), "synopsis": pub.get("synopsis", ""),
            "is_adult": bool(pub.get("is_adult")),
            "publish_settings": {
                "audio": priv.get("audio_settings") or {},
                "multiplayer": {k: priv[k] for k in _MULTIPLAYER_FIELDS if k in priv},
            },
            "refs": [{"node_id": n} for n in [world_id] + char_ids + scene_ids + event_ids]})

        return {"work": work_id, "world": [world_id], "character": char_ids,
                "scene": scene_ids, "event": event_ids}

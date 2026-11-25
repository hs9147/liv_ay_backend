"""Source Content 노드 그래프 CRUD — `studio_nodes` (확정 스키마 명세 v3.0).

v2.0(B: 임베드)·v1.0(프로젝트 종속 노드)를 대체하는 노드 그래프(A) 구현.
- 1급 독립 노드(character/event/scene/world/asset/work), **top-level**(owner 스코프) — 재사용 위해 프로젝트에 안 가둠.
- **노드 단위 편집**: 노드마다 조건부 쓰기(base_updated_at, 409).
- **노드 단위 버전**: `studio_nodes/{id}/versions/{n}` 스냅샷 + `version` 단조 증가.
- **기본 원작자 단독 사용**(결정 15-6): 참조·무결성은 owner 노드 범위.
- scene 노드 본문(text/summary)은 Supabase `studio_scene_nodes`(node_id 키, backend 전용).
- E9 인물 상수/변수(variables 델타) + display/final 파생.
"""
import json
from copy import deepcopy
import logging
import math
import uuid
from datetime import datetime, timezone

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.models.studio import StudioGraphNodeCreateRequest

from app.core.errors import AppError, AppPermissionError
from app.core.supabase_client import get_supabase

logger = logging.getLogger(__name__)

MAX_NODES_PER_USER = 5000  # 운영 조정 가능 (owner 스코프 노드 총량)

# Firestore 문서 하나의 한도는 1MiB다. 노드 문서에는 cuts·shots처럼 **편집할수록
# 자라는** 구조가 들어가고, 발행은 그 문서를 버전 스냅샷으로 한 벌 더 쓴다. 한도에
# 닿으면 그때부터 저장도 발행도 거부되는데, 그건 작가가 이미 다 그려 놓은 뒤다.
# 여기서 미리 막고, 씬은 본문(Supabase)이 스냅샷에 합쳐지므로 그만큼 여유를 둔다.
NODE_MAX_BYTES = 400_000
# migration 004가 "본문은 최대 100KB"라고 적어 둔 값. 지금까지 그건 주석이었다.
SCENE_TEXT_MAX_BYTES = 100_000

# 타입별 Firestore 허용 필드 (단일 언어 — K5). scene의 text/summary는 Supabase(아래).
_FIELDS: dict[str, set[str]] = {
    "character": {"name", "static", "behavioral", "variables", "is_protagonist"},
    "event": {"name", "description", "participants", "scene_refs", "stage_range",
              "triggers", "priority", "allow_repeat"},
    # cuts: 웹툰(세로 스크롤)·코믹스(장별) 컷 구성 (v3.0 §5.3). 씬 본문에서 초벌을 뽑고
    # 작가가 고친 결과가 여기 쌓인다. 본문(text)과 달리 구조라서 Firestore에 둔다 —
    # Supabase 쪽은 산문 원문 전용이다.
    # shots: 쇼츠 샷 리스트 (v1.3 §5.6). 컷에서 뽑아 카메라·길이·자막을 얹은 것 —
    # 컷과 같은 씬에 나란히 산다. 어느 컷에서 나왔는지(cut_id)를 들고 다니지만
    # **컷이 바뀌어도 따라 바뀌지 않는다**: 샷은 고쳐 놓은 별개의 판이다.
    "scene": {"title", "character_refs", "event_ref", "event_stage_labels", "cuts", "shots"},
    "world": {"name", "era", "time_of_day", "special", "description", "lore_text",
              "glossary", "background_image"},
    "asset": {"kind", "gcs_url", "mime", "width", "height", "bytes", "gen_meta"},
    # is_adult: 발행이 `work.get("is_adult")`를 읽는데 여기 없어서 **켤 방법이 없었다** —
    # 스튜디오에서 만든 작품은 늘 전체 이용가로 나갔고, 이관도 그 값을 잃었다.
    # goods: POD 굿즈 디자인 항목 (v1.3 §5.2). 상품 종류 + 쓸 에셋 + 이름.
    # 주문·정산은 POD 파트너 계약(D-2)에 걸려 있지만 **디자인 저작은 안 걸린다** —
    # 어느 캐릭터를 무슨 상품으로 낼지는 계약 없이도 정해 둘 수 있다.
    # translations는 여기 없다 — 본문은 Supabase(`studio_work_translations`, 007)에 있고
    # Firestore에는 `translations_locales` 색인만 서버가 적는다. 노드 편집으로 쓰는 길을
    # 열어 두면 다시 문서 하나에 원문 3배가 쌓인다. 수동 오버라이드가 필요해지면
    # locale 단위 라우트로 받는다 — 그 편이 크기도 유계다.
    "work": {"kind", "title", "synopsis", "refs", "publish_settings",
             "is_adult", "goods"},
}
# provenance: 이 노드가 orrery(페르소나 세계 엔진, 옛 이름 society) 세계의 어느 사건들에서
# 거둬졌는가 (첫 세계 리모델 §4).
# 작품 노드에 장부로 두면 노드를 다른 작품에 쓰거나 작품을 지울 때 출처가 떨어진다 —
# 노드가 제 출처를 들고 다닌다. 스튜디오 안에서만 쓰고 발행물에는 안 나간다.
for _t in ("world", "character", "event", "scene"):
    _FIELDS[_t].add("provenance")
_SCENE_SUPABASE_FIELDS = {"text", "summary"}
_TRANSLATIONS_TABLE = "studio_work_translations"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_node_id() -> str:
    return f"nd_{uuid.uuid4().hex[:12]}"


def _deep_merge(base: dict, overlay: dict) -> None:
    for key, val in overlay.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], val)
        else:
            base[key] = val


def _node_refs(node: dict) -> list[str]:
    """이 노드가 참조하는 node_id 목록 (참조 무결성용)."""
    t, refs = node.get("type"), []
    if t == "work":
        refs += [r.get("node_id") for r in node.get("refs") or []]
        # 굿즈가 쓰는 에셋도 참조다. 인쇄 파일의 원본이 지워지면 그 굿즈는 만들 수 없다.
        refs += [g.get("asset") for g in node.get("goods") or []]
    elif t == "event":
        refs += node.get("scene_refs") or []
        refs += [p.get("node_id") for p in node.get("participants") or []]
    elif t == "scene":
        refs += node.get("character_refs") or []
        refs.append(node.get("event_ref"))
        # 컷이 가리키는 배경 에셋·인물도 참조다. 빼면 컷에 쓰인 배경을 지울 수 있고,
        # 그때 컷은 **오류 없이** 빈 칸으로 그려진다 — 작가는 미리보기를 열기 전까지 모른다.
        for cut in node.get("cuts") or []:
            refs.append(cut.get("background"))
            refs += [c.get("node_id") for c in cut.get("characters") or []]
            refs += [b.get("speaker") for b in cut.get("bubbles") or []]
        # 샷도 같은 것을 가리킨다. 컷을 지우고 샷만 남긴 씬에서는 여기가 유일한 참조다.
        for shot in node.get("shots") or []:
            refs.append(shot.get("background"))
            refs += [c.get("node_id") for c in shot.get("characters") or []]
            refs.append(shot.get("speaker"))
    elif t == "character":
        refs += [v.get("scene_ref") for v in node.get("variables") or []]
        static = node.get("static") or {}
        refs += [static.get("base_image"), static.get("closeup_image")]
    elif t == "world":
        refs.append(node.get("background_image"))
    return [r for r in refs if r]


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# 세계 엔진 이름이 society → orrery로 바뀌었다. 새로 거두면 "orrery"를 싣지만, 이미 저장된
# 노드와 옛 클라이언트가 통째로 다시 보내는 출처에는 "society"가 남아 있으니 둘 다 받는다.
_PROVENANCE_SOURCES = {"orrery", "society"}


def _check_provenance(p) -> None:
    """{source:"orrery"|"society", world, event_ids[], harvested_at, member?, touches?, intensity?}."""
    def bad(field: str):
        raise AppError("STUDIO_NODE_INVALID_PROVENANCE", field=field)

    if not isinstance(p, dict):
        bad("provenance")
    unknown = set(p) - {"source", "world", "event_ids", "harvested_at", "member", "touches", "intensity"}
    if unknown:
        bad(sorted(unknown)[0])
    if p.get("source") not in _PROVENANCE_SOURCES:
        bad("source")
    if not isinstance(p.get("world"), str) or not p["world"]:
        bad("world")
    ids = p.get("event_ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        bad("event_ids")
    try:
        datetime.fromisoformat(p.get("harvested_at"))
    except (TypeError, ValueError):
        bad("harvested_at")
    if "member" in p and not isinstance(p["member"], str):
        bad("member")
    touches = p.get("touches", {})
    if not isinstance(touches, dict) or not all(
            isinstance(k, str) and _number(v) for k, v in touches.items()):
        bad("touches")
    if "intensity" in p and not _number(p["intensity"]):
        bad("intensity")


class StudioNodeGraphService:
    def __init__(self, db: Client, sb=None):
        self.db = db
        self.sb = sb if sb is not None else get_supabase()

    def _col(self):
        return self.db.collection("studio_nodes")

    def _ref(self, node_id: str):
        return self._col().document(node_id)

    def _get_owned(self, uid: str, node_id: str) -> dict:
        doc = self._ref(node_id).get()
        if not doc.exists:
            raise AppError("STUDIO_NODE_NOT_FOUND")
        data = doc.to_dict() or {}
        if data.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        return data

    # ── scene 본문 Supabase 접근 (studio_scene_nodes — node_id 키) ──
    def _scene_body(self, node_id: str) -> dict:
        resp = self.sb.table("studio_scene_nodes").select("*").eq("node_id", node_id).execute()
        rows = resp.data or []
        return rows[0] if rows else {}

    def _write_scene_body(self, uid: str, node_id: str, data: dict) -> None:
        body = {k: data[k] for k in _SCENE_SUPABASE_FIELDS if k in data}
        if not body:
            return
        text_bytes = len((body.get("text") or "").encode("utf-8"))
        if text_bytes > SCENE_TEXT_MAX_BYTES:
            raise AppError("STUDIO_SCENE_TEXT_TOO_LARGE",
                           bytes=text_bytes, max_bytes=SCENE_TEXT_MAX_BYTES)
        row = {"node_id": node_id, "owner_uid": uid, "updated_at": _now().isoformat(), **body}
        existing = self.sb.table("studio_scene_nodes").select("node_id").eq("node_id", node_id).execute()
        if existing.data:
            self.sb.table("studio_scene_nodes").update(row).eq("node_id", node_id).execute()
        else:
            self.sb.table("studio_scene_nodes").insert(row).execute()

    # ── work 번역 레이어 Supabase 접근 (studio_work_translations — work+locale 키) ──
    def work_translation(self, uid: str, work_node_id: str, locale: str) -> dict:
        """그 locale의 번역 본문. 없으면 빈 dict — 추측하지 않는다.

        이전에는 `work.translations`에 전 locale이 함께 들어 있었다. 그 자리에 남아
        있는 작품이 익스포트에서 번역을 잃지 않도록 여기서 함께 읽는다. 다시 번역하면
        새 자리로 옮겨 가고(`node_translate_service`), 그때 옛 필드는 지워진다.
        """
        work = self._get_owned(uid, work_node_id)
        resp = (self.sb.table(_TRANSLATIONS_TABLE).select("*")
                .eq("work_node_id", work_node_id).eq("locale", locale).execute())
        rows = resp.data or []
        if rows:
            return rows[0].get("payload") or {}
        return (work.get("translations") or {}).get(locale) or {}

    def write_work_translation(self, uid: str, work_node_id: str, locale: str,
                               payload: dict) -> None:
        row = {"work_node_id": work_node_id, "owner_uid": uid, "locale": locale,
               "payload": payload, "updated_at": _now().isoformat()}
        existing = (self.sb.table(_TRANSLATIONS_TABLE).select("work_node_id")
                    .eq("work_node_id", work_node_id).eq("locale", locale).execute())
        if existing.data:
            (self.sb.table(_TRANSLATIONS_TABLE).update(row)
             .eq("work_node_id", work_node_id).eq("locale", locale).execute())
        else:
            self.sb.table(_TRANSLATIONS_TABLE).insert(row).execute()

    @staticmethod
    def _split_scene(data: dict) -> tuple[dict, dict]:
        fs = {k: v for k, v in data.items() if k not in _SCENE_SUPABASE_FIELDS}
        sb = {k: v for k, v in data.items() if k in _SCENE_SUPABASE_FIELDS}
        return fs, sb

    @staticmethod
    def _check_size(data: dict) -> None:
        """Firestore로 갈 부분의 크기. 넘으면 저장이 아니라 **발행이** 먼저 깨진다."""
        size = len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
        if size > NODE_MAX_BYTES:
            raise AppError("STUDIO_NODE_TOO_LARGE", bytes=size, max_bytes=NODE_MAX_BYTES)

    def _validate(self, node_type: str, data: dict) -> None:
        allowed = _FIELDS[node_type] | (_SCENE_SUPABASE_FIELDS if node_type == "scene" else set())
        unknown = set(data) - allowed
        if unknown:
            raise AppError("STUDIO_NODE_UNKNOWN_FIELDS", type=node_type, fields=sorted(unknown))
        if "provenance" in data:
            _check_provenance(data["provenance"])

    # ── CRUD ─────────────────────────────────────────────────

    def list_nodes(self, uid: str, node_type: str | None = None) -> list[dict]:
        q = self._col().where(filter=FieldFilter("owner_uid", "==", uid))
        nodes = [d.to_dict() for d in q.stream()]
        if node_type:
            nodes = [n for n in nodes if n.get("type") == node_type]
        nodes.sort(key=lambda n: (n.get("type") or "", n.get("order") or 0))
        return nodes

    def _node_count(self, uid: str) -> int:
        """소유 노드 수. 집계로 센다 — 문서를 끌어오면 안 된다.

        이관은 노드를 수백 개 만들고, 그때마다 이 검사가 돈다. 전부 읽어 세면
        비용이 제곱으로 붙어 한 작품 이관이 분 단위가 된다(실측 90초 → 291초).
        """
        q = self._col().where(filter=FieldFilter("owner_uid", "==", uid))
        return q.count().get()[0][0].value

    def create_node(self, uid: str, req, origin: dict | None = None, primary_locale: str = "ko") -> dict:
        """노드 생성. `origin`은 **서버만 정한다** — 이 노드가 어디서 왔는가.

        REST 요청으로는 못 넣는다(`_FIELDS`에 없어 `_validate`가 거른다). 생성형 AI
        산출물 표시의 근거가 되므로 작성자가 지우거나 위조할 수 있으면 안 된다 —
        표시할 근거를 사용자가 통제하면 그 표시는 표시가 아니다.
        """
        if self._node_count(uid) >= MAX_NODES_PER_USER:
            raise AppError("STUDIO_NODE_LIMIT", max_nodes=MAX_NODES_PER_USER)
        self._validate(req.type, req.data)
        now = _now()
        node_id = _new_node_id()
        order = req.order if req.order is not None else now.timestamp()
        fs_data = req.data
        if req.type == "scene":
            fs_data, sb_data = self._split_scene(req.data)
            self._write_scene_body(uid, node_id, sb_data)
        self._check_size(fs_data)
        node = {
            "node_id": node_id,
            "type": req.type,
            "owner_uid": uid,
            "version": 1,
            "order": order,
            "license": {"mode": "private"},   # 기본 원작자 단독 사용 (결정 15-6)
            "origin": origin,
            "primary_locale": primary_locale,
            "created_at": now,
            "updated_at": now,
            **fs_data,
        }
        self._ref(node_id).set(node)
        return self.get_node(uid, node_id) if req.type == "scene" else node

    def add_episode(self, uid: str, work_id: str, title: str | None) -> dict:
        """작품에 회차를 하나 더한다 — **노드 세우기와 잇기를 한 요청에서.**

        클라이언트가 둘로 나눠 하면 사이에서 끊길 때 미아가 생긴다(노드는 섰는데 어느
        작품도 가리키지 않는다). 여기서는 잇는 데 실패하면 **방금 만든 노드를 도로
        지운다** — 서버가 만든 것은 서버가 치운다.

        회차도 work 노드다(계층은 관계로만 표현한다). 매체(`kind`)는 작품이 정하므로
        물려준다 — 회차마다 다른 매체로 나가는 시리즈는 없다.
        """
        work = self._get_owned(uid, work_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_NOT_FOUND")

        refs = [r.get("node_id") for r in (work.get("refs") or []) if r.get("node_id")]
        episodes = [
            r for r in refs
            if (self._ref(r).get().to_dict() or {}).get("type") == "work"
        ]
        data: dict = {"title": title or f"{len(episodes) + 1}화"}
        if isinstance(work.get("kind"), str):
            data["kind"] = work["kind"]

        episode = self.create_node(
            uid,
            StudioGraphNodeCreateRequest(type="work", order=float(len(episodes)), data=data),
        )
        try:
            self._ref(work_id).update({
                "refs": [{"node_id": r} for r in refs] + [{"node_id": episode["node_id"]}],
                "updated_at": _now(),
            })
        except Exception:
            # 잇지 못했으면 세운 것도 없던 일로 한다.
            self._ref(episode["node_id"]).delete()
            raise
        return episode

    def get_node(self, uid: str, node_id: str) -> dict:
        node = self._get_owned(uid, node_id)
        if node.get("type") == "scene":
            body = self._scene_body(node_id)
            node = {**node, "text": body.get("text", ""), "summary": body.get("summary", "")}
        return node

    def fork_node(self, uid: str, node_id: str, req) -> dict:
        current = self.get_node(uid, node_id)
        # 초안 내용도 복사하므로 버전 번호만으로 동시 편집을 검출할 수 없다.
        if current["updated_at"] != req.base_updated_at:
            raise AppError("STUDIO_NODE_CONFLICT", server_updated_at=current["updated_at"].isoformat())
        source = (self.read_version(uid, node_id, req.version_no)
                  if req.version_no is not None else current)
        fields = _FIELDS[current["type"]] | (_SCENE_SUPABASE_FIELDS if current["type"] == "scene" else set())
        data = deepcopy({k: v for k, v in source.items() if k in fields})
        origin = deepcopy(source.get("origin") or {})
        origin.update({"forked_from": node_id, "at_version": req.version_no or current["version"],
                       "at_updated_at": source.get("updated_at")})
        return self.create_node(uid, StudioGraphNodeCreateRequest(type=current["type"], data=data),
                                origin=origin, primary_locale=source.get("primary_locale", "ko"))

    def update_node(self, uid: str, node_id: str, req) -> dict:
        node = self._get_owned(uid, node_id)
        stored = node.get("updated_at")
        if stored is not None and stored.replace(microsecond=0) != req.base_updated_at.replace(microsecond=0):
            raise AppError("STUDIO_NODE_CONFLICT", server_updated_at=stored.isoformat())
        updates: dict = {}
        if req.data is not None:
            self._validate(node["type"], req.data)
            data = req.data
            if node["type"] == "scene":
                data, sb_data = self._split_scene(req.data)
                self._write_scene_body(uid, node_id, sb_data)
            updates.update(data)
        if req.order is not None:
            updates["order"] = req.order
        if not updates:
            return self.get_node(uid, node_id)
        # 패치가 아니라 **합친 결과**를 잰다 — cuts를 조금씩 더하는 편집에서는 매 패치가
        # 작고, 한도에 닿는 것은 쌓인 쪽이다.
        self._check_size({**node, **updates})
        updates["updated_at"] = _now()
        self._ref(node_id).update(updates)
        return self.get_node(uid, node_id)

    def delete_node(self, uid: str, node_id: str) -> None:
        node = self._get_owned(uid, node_id)
        referrers = self._find_referrers(uid, node_id)
        if referrers:
            raise AppError("STUDIO_NODE_REFERENCED", referrers=referrers[:20])
        if node.get("type") == "scene":
            self.sb.table("studio_scene_nodes").delete().eq("node_id", node_id).execute()
        elif node.get("type") == "work":
            (self.sb.table(_TRANSLATIONS_TABLE).delete()
             .eq("work_node_id", node_id).execute())
        elif node.get("type") == "world":
            # glossary/lore 사본+임베딩. 인덱싱 훅은 저장할 때만 청소하므로 여기서
            # 안 지우면 노드가 사라진 뒤에도 RAG가 그 세계관을 계속 물어 온다.
            self.sb.table("studio_rag").delete().eq("node_id", node_id).execute()
        elif node.get("type") == "asset" and node.get("gcs_url"):
            # 그림 파일. 참조 중인 에셋은 위에서 이미 막혔고, 발행물은 제 사본을
            # 들고 있으므로(VN은 contents/로 복제, 웹툰은 클라가 구운 픽셀) 지워도
            # 나간 것이 깨지지 않는다. 안 지우면 아무도 못 찾는 채로 요금만 낸다.
            from app.shared.media_storage import delete_by_url
            delete_by_url(node["gcs_url"])
        for snap in self._ref(node_id).collection("versions").stream():
            self._ref(node_id).collection("versions").document(snap.to_dict()["version_no"]).delete()
        self._ref(node_id).delete()

    # ── 노드 단위 버전 ────────────────────────────────────────

    def create_version(self, uid: str, node_id: str, event: str = "publish") -> dict:
        """현재 상태를 versions/{version}에 동결하고 노드 version을 증가."""
        node = self._get_owned(uid, node_id)
        snapshot = self.get_node(uid, node_id)  # scene 본문 포함
        version_no = node.get("version", 1)
        meta = {
            "version_no": str(version_no),
            "event": event,
            "created_at": _now(),
            "snapshot": snapshot,   # 실배포는 본문을 GCS로 오프로드 (기존 serializer 재사용)
        }
        self._ref(node_id).collection("versions").document(str(version_no)).set(meta)
        self._ref(node_id).update({"version": version_no + 1, "updated_at": _now()})
        return {"version_no": version_no, "event": event}

    def list_versions(self, uid: str, node_id: str) -> list[dict]:
        self._get_owned(uid, node_id)
        vers = [{"version_no": int(d.to_dict()["version_no"]), "event": d.to_dict().get("event"),
                 "created_at": d.to_dict().get("created_at")}
                for d in self._ref(node_id).collection("versions").stream()]
        vers.sort(key=lambda v: v["version_no"])
        return vers

    def latest_version(self, node_id: str) -> int | None:
        """versions/ 중 최대 version_no (없으면 None). 참조 pin 갱신 대상."""
        nums = [int(d.to_dict()["version_no"]) for d in self._ref(node_id).collection("versions").stream()]
        return max(nums) if nums else None

    def version_snapshot(self, node_id: str, version_no: int) -> dict:
        doc = self._ref(node_id).collection("versions").document(str(version_no)).get()
        if not doc.exists:
            raise AppError("STUDIO_VERSION_NOT_FOUND", node_id=node_id, version_no=version_no)
        return (doc.to_dict() or {}).get("snapshot") or {}

    def read_version(self, uid: str, node_id: str, version_no: int) -> dict:
        """소유권을 확인하고 그 판의 스냅샷을 준다. 복원 전에 무엇이 들어 있는지 보라고 있는 것."""
        self._get_owned(uid, node_id)
        return self.version_snapshot(node_id, version_no)

    def restore_version(self, uid: str, node_id: str, version_no: int) -> dict:
        """그 판의 내용을 현재 노드에 되돌린다.

        **되돌리기 전에 지금 상태를 한 판 얼린다.** 되돌린 것을 되돌릴 수 없으면 그건
        되돌리기가 아니라 덮어쓰기다 — 작가가 잘못 눌렀을 때 돌아올 자리가 있어야 한다.

        타입별 허용 필드만 쓴다. 스냅샷에는 owner_uid·type·created_at·version 같은 것도
        들어 있는데, 그걸 되돌리면 소유권이나 버전 카운터가 과거로 돌아간다.
        """
        node = self._get_owned(uid, node_id)
        snapshot = self.version_snapshot(node_id, version_no)   # 없으면 여기서 멈춘다
        self.create_version(uid, node_id, event="restore")

        allowed = _FIELDS.get(node["type"], set())
        data = {k: v for k, v in snapshot.items() if k in allowed}
        if node["type"] == "scene":
            body = {k: snapshot[k] for k in _SCENE_SUPABASE_FIELDS if k in snapshot}
            if body:
                self._write_scene_body(uid, node_id, body)

        data["updated_at"] = _now()
        self._ref(node_id).update(data)
        return self.get_node(uid, node_id)

    # ── E9 인물 상수/변수 파생 상태 ───────────────────────────

    def character_state(self, uid: str, node_id: str, mode: str = "display") -> dict:
        """원형(상수) + 변수 델타 누적. mode: display=최초(min order), final=최종(max order).

        variables[] = [{order, delta, scene_ref?}]. 임의 시점 = baseline + (그 이하 order 델타 누적).
        속편·콜래보는 final 참조 (v3.0 §2.2).
        """
        node = self._get_owned(uid, node_id)
        if node.get("type") != "character":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="character")
        archetype: dict = {}
        _deep_merge(archetype, node.get("static") or {})
        _deep_merge(archetype, node.get("behavioral") or {})

        variables = node.get("variables") or []
        ordered = sorted(variables, key=lambda v: (v.get("order") if v.get("order") is not None else math.inf))
        state: dict = {}
        at = None
        if ordered:
            min_order = ordered[0].get("order")
            if mode == "display":  # 최초 = 그 이하(=최소 order) 델타 전부 (등장 씬 관계 다수 포함)
                applied, at = [v for v in ordered if v.get("order") == min_order], min_order
            else:                  # 최종 = 전부 누적
                applied, at = ordered, ordered[-1].get("order")
            for v in applied:
                _deep_merge(state, v.get("delta") or {})
        return {"archetype": archetype, "state": state, "at_order": at}

    # ── 내부 ─────────────────────────────────────────────────

    def _find_referrers(self, uid: str, node_id: str) -> list[dict]:
        """owner 노드 중 node_id를 참조하는 것 (기본 원작자 단독 사용 — owner 범위)."""
        referrers = []
        for d in self._col().where(filter=FieldFilter("owner_uid", "==", uid)).stream():
            n = d.to_dict() or {}
            if n.get("node_id") == node_id:
                continue
            if node_id in _node_refs(n):
                referrers.append({"node_id": n.get("node_id"), "type": n.get("type")})
        return referrers

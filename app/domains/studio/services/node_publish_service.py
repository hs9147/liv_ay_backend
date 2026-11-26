"""VN 발행 — Work 노드 → contents_* (스키마 명세 v3.0, 기존 create_content 재사용).

파이프라인: 검증·매핑 → publish 버전(Work 노드) → create_content(기존 경로) → A-4 마커·
studio_meta → 발행 이력(Work 노드). 신규 발행 실패 시 생성 문서 롤백.
- 단일 언어(K5): 노드 필드 그대로(i18n 맵 없음).
- **initial_relations = 각 캐릭터의 최초(min-scene) 관계에서 도출**(v3.0 §2.2 — E9 동형).
- 에셋 GCS 복제·URL 치환은 후속(시드엔 asset 노드 없음).
"""
import json
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService

logger = logging.getLogger(__name__)

def publish_meta(work: dict) -> dict:
    """Work → 발행 메타(제목·소개·성인). 제목은 필수, 소개가 없으면 제목."""
    if work.get("type") != "work":
        raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
    title = (work.get("title") or "").strip()
    if not title:
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="title")
    return {"title": title, "synopsis": (work.get("synopsis") or "").strip() or title,
            "is_adult": bool(work.get("is_adult"))}


def studio_source_text(work: dict, by_id: dict, scene_bodies: dict) -> str:
    """Work → 원작 도서관의 원문. 세계 설정을 앞에 두고 씬을 순서대로 '제N회 제목'으로 잇는다."""
    def typed(t):
        return [by_id[r["node_id"]] for r in work.get("refs") or []
                if by_id.get(r.get("node_id"), {}).get("type") == t]
    world = (typed("world") or [None])[0]
    parts = [lore] if (lore := ((world or {}).get("lore_text") or "").strip()) else []
    scenes = sorted(typed("scene"), key=lambda n: n.get("order") or 0)
    for no, sc in enumerate(scenes, start=1):
        text = ((scene_bodies.get(sc["node_id"]) or {}).get("text") or "").strip()
        if text:
            parts.append(f"제{no}회 {(sc.get('title') or '').strip()}".rstrip() + "\n" + text)
    source = "\n\n".join(parts)
    if not source.strip():
        raise AppError("STUDIO_PUBLISH_VALIDATION", field="context")
    return source


def ai_provenance(by_id: dict) -> dict:
    """이 발행물에 생성형 AI가 **증명 가능하게** 관여한 축 (표시 의무의 근거 데이터).

    발행 경계를 넘기지 않으면 소비 표면(universe)은 표시할 근거가 없다 — 지금까지
    `gen_meta`는 `studio_nodes`에만 남고 발행물에는 URL만 갔다.

    **증명할 수 있는 것만 담는다.** 두 축을 나눠 두는 이유가 그것이다:

    - `images`: asset 노드의 `gen_meta`가 곧 증거다(생성 프롬프트·과금 기록).
      **이 플랫폼에는 사용자가 소재를 올리는 경로가 없다**(유일한 업로드는 관리자
      공지용과, 웹툰·영상의 **렌더 결과** — 그것은 소재가 아니라 이 그래프를 구워 낸
      것이라 근거는 여전히 여기서 나온다. universe 업로드 스키마 v1 §1).
      그래서 실제로는 콘텐츠 이미지가 전부 AI 산출물이고, `gen_meta`가
      없는 asset은 "작가가 그린 것"이 아니라 **이상 상태**다(URL을 직접 꽂은 노드).
      그래도 근거 없이 AI라고 단정하지 않는다 — 없는 증거를 있다고 하는 쪽이 더 나쁘다.
    - `text_ai_assisted`: 노드가 AI 추출을 거쳐 생겼다는 것(`origin.kind`). **본문을
      AI가 썼다는 뜻이 아니다** — 원문은 작가 것이고 AI는 나누는 일을 했다. 다만 그
      과정에서 원문이 그대로 옮겨졌는지 증명할 수 없어 "거쳤다"까지만 말한다.

    손으로 쓴 글을 AI 생성으로 표시하는 것도 틀린 표시이므로, 근거 없는 축은 False다.
    """
    from app.shared import ai_provenance as prov
    return {
        prov.IMAGES: any(
            n.get("type") == "asset" and n.get("gen_meta") for n in by_id.values()),
        prov.TEXT_AI_ASSISTED: any(
            (n.get("origin") or {}).get("kind") == "ai_extract" for n in by_id.values()),
    }


def diff_against_published(meta: dict, source: str, pub: dict, published_source: str) -> list[dict]:
    """다음 발행이 **무엇을 바꾸는가** — 지금 만들 원문·메타와 지금 나가 있는 발행물의 차이.

    비교 대상은 노드 스냅샷이 아니라 **발행물**이다(씬 본문이 바뀌었는데 "변경 없음"이라고
    말하면 안 된다). 회 단위로 본문을 대 본다. 빈 목록이 곧 "바뀐 것 없음"이다.
    """
    from app.domains.canon.segment import split_chapters
    changes = []
    for field, current in (("title", pub.get("title", "")),
                           ("synopsis", pub.get("synopsis", "")),
                           ("is_adult", bool(pub.get("is_adult")))):
        if meta.get(field) != current:
            changes.append({"field": field, "from": current, "to": meta.get(field)})
    old = [published_source[c.start:c.end].strip() for c in split_chapters(published_source)] if published_source else []
    new = [source[c.start:c.end].strip() for c in split_chapters(source)]
    changed = sum(1 for a, b in zip(old, new) if a != b)
    if len(old) != len(new) or changed:
        changes.append({"field": "chapters", "before": len(old), "after": len(new), "changed": changed})
    return changes


class StudioNodePublishService:
    def __init__(self, db: Client, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)

    def _write_studio_field(self, work: dict, work_node_id: str, key: str, value) -> None:
        """`studio.{key}`만 바꾸고 형제 키는 그대로 둔다.

        `.update({"studio": {...}})`는 Firestore에서 "studio" 필드 **전체를 갈아
        끼운다** — 중첩 맵의 부분 병합이 아니다. VN(`published`)과 전자책
        (`published_ebook`) 이력이 이제 이 필드를 나눠 쓰므로, 한쪽을 쓸 때 그대로
        쓰면 다른 쪽 이력이 사라진다. 그래서 여기서 먼저 파이썬으로 합친 다음 통째로
        쓴다 — 페이크 테스트 더블의 얕은 `.update()`와도, 실제 Firestore의 필드
        치환과도 같은 결과가 나오는 유일한 방법이다.
        """
        merged = dict(work.get("studio") or {})
        merged[key] = value
        self.graph._ref(work_node_id).update({"studio": merged})

    def _referenced_assets(self, uid: str, by_id: dict) -> list[dict]:
        """캐릭터(base/closeup)·world(background)가 참조하는 asset 노드.

        발행물에 실제로 들어가는 것만 — `gcs_url`이 빈 노드는 그림이 없으므로 URL
        치환에도, 생성형 AI 표시 판정에도 셈하지 않는다.
        """
        asset_ids = set()
        for n in by_id.values():
            if n.get("type") == "character":
                st = n.get("static") or {}
                asset_ids |= {st.get("base_image"), st.get("closeup_image")}
            elif n.get("type") == "world":
                asset_ids.add(n.get("background_image"))
        assets = []
        for aid in {a for a in asset_ids if a}:
            try:
                node = self.graph.get_node(uid, aid)
            except AppError:
                continue
            if node.get("type") == "asset" and node.get("gcs_url"):
                assets.append(node)
        return assets

    def _gather_asset_urls(self, uid: str, by_id: dict) -> dict:
        """asset 노드 → studio_assets URL."""
        return {n["node_id"]: n["gcs_url"] for n in self._referenced_assets(uid, by_id)}

    def _copy_asset(self, src_url: str, dest_path: str) -> str:
        from google.cloud import storage
        bucket_name = get_settings().gcs_bucket_name
        prefix = f"https://storage.googleapis.com/{bucket_name}/"
        if not src_url.startswith(prefix):
            raise AppError("STUDIO_PUBLISH_ASSET_COPY_FAILED", url=src_url)
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        bucket.copy_blob(bucket.blob(src_url[len(prefix):]), bucket, dest_path)
        return f"{prefix}{dest_path}"

    def _gather(self, uid: str, work: dict):
        """Work가 참조하는 노드들 + scene 본문(Supabase) 수집."""
        by_id, scene_bodies = {}, {}
        for r in work.get("refs") or []:
            nid = r.get("node_id")
            node = self.graph.get_node(uid, nid)   # scene은 Supabase 본문 병합됨
            by_id[nid] = node
            if node.get("type") == "scene":
                scene_bodies[nid] = {"text": node.get("text", ""), "summary": node.get("summary", "")}
        return by_id, scene_bodies

    def publish(self, uid: str, work_node_id: str) -> dict:
        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        meta = publish_meta(work)
        by_id, scene_bodies = self._gather(uid, work)

        # 재발행 판정 (기존 create_content 갱신 경로 재사용). 해제한 이력은 세지 않는다 —
        # 해제 뒤 발행은 새 content_id로 나가는 것이 결정 5다.
        published = ((work.get("studio") or {}).get("published")) or []
        live = self._live_publications(work)
        existing = live[-1] if live else None
        publish_no = (existing["publish_no"] + 1) if existing else 1

        # publish 버전 스냅샷 (노드 단위 버전)
        version = self.graph.create_version(uid, work_node_id, "publish")

        nickname = (self.db.collection("users").document(uid).get().to_dict() or {}).get("nickname", "")
        # 콘텐츠 = 원문 + 원작 도서관. 씬을 순서대로 '제N회 제목'으로 이어 원문을 만들고,
        # 도서관은 포트 구현이 백그라운드로 짓는다(shared 포트 — 도메인 경계를 넘지 않는다).
        from app.shared.content_publishing import create_content
        content_id = create_content(
            self.db, uid, content_id=existing["content_id"] if existing else None,
            title=meta["title"], synopsis=meta["synopsis"], is_adult=meta["is_adult"],
            text=studio_source_text(work, by_id, scene_bodies), nickname=nickname)
        is_new = existing is None

        pub_ref = self.db.collection("contents_public").document(content_id)
        priv_ref = self.db.collection("contents_private").document(content_id)
        now = datetime.now(timezone.utc)
        try:
            assets = self._referenced_assets(uid, by_id)
            # 생성형 AI 표시의 근거 — 소비 표면이 읽을 수 있게 발행 문서에 남긴다.
            # 여기 없으면 universe는 표시하고 싶어도 붙일 데이터가 없다.
            pub_ref.update({"managed_by_studio": True, "updated_at": now,  # A-4 단일 원본
                            "ai_provenance": ai_provenance({
                                **by_id, **{n["node_id"]: n for n in assets}})})
            priv_ref.update({"studio_meta": {
                "source_work_id": work_node_id, "publish_no": publish_no,
                "source_version_no": version["version_no"]}, "updated_at": now})

            # 자동 검사: 최종 문서에 studio_assets/ 문자열 0건 (매핑 명세 §6)
            for ref in (pub_ref, priv_ref):
                if "studio_assets/" in json.dumps(ref.get().to_dict(), default=str, ensure_ascii=False):
                    raise AppError("STUDIO_PUBLISH_LEAKED_ASSET_URL")
        except Exception:
            if is_new:
                pub_ref.delete()
                priv_ref.delete()
            raise

        entry = {"content_id": content_id, "publish_no": publish_no, "published_at": now,
                 "source_version_no": version["version_no"]}
        self._write_studio_field(work, work_node_id, "published", published + [entry])

        logger.info(f"VN published: {content_id} (no={publish_no}) from work {work_node_id} by {uid}")
        return {"content_id": content_id, "publish_no": publish_no,
                "source_version_no": version["version_no"], "status": "building"}

    def publish_ebook(self, uid: str, work_node_id: str) -> dict:
        """Work 노드 → 전자책 (총괄 확정 2026-08 — studio 산출물이 universe로).

        VN 발행과 다르다: 평가 관문이 없고(발행이 곧 등록), A-4 마커도 없다(경쟁할
        앱 편집 경로가 없다). 그래서 여기는 `create_content` 포트가 아니라
        `publish_ebook` 포트를 부르고, 발행 이력도 VN과 **다른 자리**
        (`studio.published_ebook`)에 쌓는다 — VN 발행물과 섞이면 `_live_publications`가
        전자책 content_id를 `contents_public`으로 착각해 조회한다.

        챕터는 씬 순서 그대로다 — 전자책 내보내기(`ExportButton`)가 이미 증명한 것과
        같은 데이터 모양이다.
        """
        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        title = (work.get("title") or "").strip()
        if not title:
            raise AppError("STUDIO_PUBLISH_VALIDATION", field="title")

        by_id, scene_bodies = self._gather(uid, work)
        ref_ids = [r.get("node_id") for r in (work.get("refs") or [])]
        scenes = sorted(
            (by_id[i] for i in ref_ids if by_id.get(i, {}).get("type") == "scene"),
            key=lambda n: n.get("order") or 0)
        chapters = [{"title": s.get("title") or "",
                     "text": (scene_bodies.get(s["node_id"]) or {}).get("text") or ""}
                    for s in scenes]
        if not chapters:
            raise AppError("STUDIO_PUBLISH_VALIDATION", field="scenes")

        history = ((work.get("studio") or {}).get("published_ebook")) or []
        live = [e for e in history if not e.get("released_at")]
        existing = live[-1] if live else None
        publish_no = (existing["publish_no"] + 1) if existing else 1

        version = self.graph.create_version(uid, work_node_id, "publish_ebook")

        from app.shared.content_publishing import publish_ebook
        content_id = publish_ebook(
            self.db, uid, existing["content_id"] if existing else None,
            title, (work.get("synopsis") or "").strip(), bool(work.get("is_adult")),
            chapters, work_node_id, version["version_no"], publish_no,
            # 전자책은 지금 그림을 담지 않으므로 `images`는 대개 False다 — 그래도 같은
            # 함수로 계산한다. 축이 늘 때 두 경로가 갈리면 한쪽만 표시가 빠진다.
            ai_provenance(by_id),
        )

        entry = {"content_id": content_id, "publish_no": publish_no,
                 "published_at": datetime.now(timezone.utc),
                 "source_version_no": version["version_no"]}
        self._write_studio_field(work, work_node_id, "published_ebook", history + [entry])

        logger.info(
            f"ebook published: {content_id} (no={publish_no}) from work {work_node_id} by {uid}")
        return {"content_id": content_id, "publish_no": publish_no,
                "source_version_no": version["version_no"]}

    def publish_comic(self, uid: str, work_node_id: str, session: str,
                      page_count: int) -> dict:
        """Work 노드 → 웹툰 (D-f 해소, 총괄 2026-08).

        전자책과 같은 규칙이다 — 평가 관문 없고, 공개 전환은 universe에 있다. 다른 것은
        **페이지가 이미 올라와 있다**는 것뿐이다. 브라우저가 굽고 서명 URL로 올린 뒤
        여기로 오며(업로드 스키마 v1), 이 메서드가 하는 첫 일은 그것을 확인하는 것이다.

        AI 표시는 올라온 파일이 아니라 **소스 그래프에서** 계산한다. 페이지는 이 노드들을
        구워 낸 것이라 근거는 여전히 여기 있고, 파일만 보고 판정하려 들면 없는 증거를
        만들어 내게 된다(스키마 §1 규칙 1).
        """
        from app.domains.studio.services.upload_grant_service import (
            StudioUploadGrantService,
        )

        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        title = (work.get("title") or "").strip()
        if not title:
            raise AppError("STUDIO_PUBLISH_VALIDATION", field="title")

        grants = StudioUploadGrantService(self.db, self.graph)
        pages = grants.verify_comic_pages(uid, work_node_id, session, page_count)

        layout = ((work.get("publish_settings") or {}).get("comic_layout")) or "webtoon"
        by_id, _ = self._gather(uid, work)

        history = ((work.get("studio") or {}).get("published_comic")) or []
        live = [e for e in history if not e.get("released_at")]
        existing = live[-1] if live else None
        publish_no = (existing["publish_no"] + 1) if existing else 1

        version = self.graph.create_version(uid, work_node_id, "publish_comic")

        from app.shared.content_publishing import publish_comic
        content_id = publish_comic(
            self.db, uid, existing["content_id"] if existing else None,
            title, (work.get("synopsis") or "").strip(), bool(work.get("is_adult")),
            layout, pages, work_node_id, version["version_no"], publish_no,
            ai_provenance(by_id),
        )

        entry = {"content_id": content_id, "publish_no": publish_no,
                 "published_at": datetime.now(timezone.utc),
                 "source_version_no": version["version_no"]}
        self._write_studio_field(work, work_node_id, "published_comic", history + [entry])
        # 낸 것만 남기고 옛 회차·버리고 간 시도를 쓸어 낸다 (스키마 U-1·U-3).
        grants.sweep_other_sessions(uid, "comics", work_node_id, session)

        logger.info(
            f"comic published: {content_id} (no={publish_no}, {len(pages)}p) "
            f"from work {work_node_id} by {uid}")
        return {"content_id": content_id, "publish_no": publish_no,
                "page_count": len(pages), "source_version_no": version["version_no"]}

    def publish_reel(self, uid: str, work_node_id: str, session: str,
                     content_type: str, declared_duration_seconds: float) -> dict:
        """Work 노드 → 쇼츠. 웹툰과 같은 길이고 산출물이 파일 하나일 뿐이다.

        `declared_*`라는 이름을 쓰는 이유는 그 값이 **잰 것이 아니기 때문**이다. 서버는
        영상을 디코딩하지 않으므로 길이를 확인할 수 없고(스키마 §4), 확인한 척하는
        이름을 붙이면 다음 사람이 그걸 믿는다.
        """
        from app.domains.studio.services.upload_grant_service import (
            StudioUploadGrantService,
        )

        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        title = (work.get("title") or "").strip()
        if not title:
            raise AppError("STUDIO_PUBLISH_VALIDATION", field="title")

        grants = StudioUploadGrantService(self.db, self.graph)
        video = grants.verify_reel_video(uid, work_node_id, session, content_type)

        by_id, _ = self._gather(uid, work)

        history = ((work.get("studio") or {}).get("published_reel")) or []
        live = [e for e in history if not e.get("released_at")]
        existing = live[-1] if live else None
        publish_no = (existing["publish_no"] + 1) if existing else 1

        version = self.graph.create_version(uid, work_node_id, "publish_reel")

        from app.shared.content_publishing import publish_reel
        content_id = publish_reel(
            self.db, uid, existing["content_id"] if existing else None,
            title, (work.get("synopsis") or "").strip(), bool(work.get("is_adult")),
            video, declared_duration_seconds, work_node_id,
            version["version_no"], publish_no, ai_provenance(by_id),
        )

        entry = {"content_id": content_id, "publish_no": publish_no,
                 "published_at": datetime.now(timezone.utc),
                 "source_version_no": version["version_no"]}
        self._write_studio_field(work, work_node_id, "published_reel", history + [entry])
        grants.sweep_other_sessions(uid, "reels", work_node_id, session)

        logger.info(f"reel published: {content_id} (no={publish_no}) "
                    f"from work {work_node_id} by {uid}")
        return {"content_id": content_id, "publish_no": publish_no,
                "source_version_no": version["version_no"]}

    @staticmethod
    def _live_publications(work: dict) -> list[dict]:
        """아직 해제하지 않은 발행 이력. 해제한 것은 더 이상 이 Work의 것이 아니다."""
        return [e for e in ((work.get("studio") or {}).get("published") or [])
                if not e.get("released_at")]

    def _published_content_id(self, uid: str, work_node_id: str) -> str:
        """이 Work가 마지막으로 발행한 콘텐츠. 발행 전에는 평가할 대상이 없다."""
        live = self._live_publications(self.graph.get_node(uid, work_node_id))
        if not live:
            raise AppError("STUDIO_WORK_NOT_PUBLISHED")
        return live[-1]["content_id"]

    def publications(self, uid: str) -> list[dict]:
        """내 Work들이 낸 발행물이 **지금 어떤 상태인가.**

        기준은 Work 노드가 들고 있는 발행 이력이다 — `contents_public`을 작가로 훑지
        않는다. 그건 앱의 창작 허브(`/content/me/list`)가 이미 답하는 질문이고, 같은
        스키마에 두 번째 목록 구현을 만드는 것이 결정 32가 막는 상태다. 여기서 묻는 것은
        더 좁다: **이 Work가 낸 그 문서**가 어떻게 되어 있는가.

        그래서 여기서만 보이는 것 셋:
        - **저작권 보류** — 등록은 되지만 공개가 막힌 상태다. 작가는 발행을 눌러 보기
          전까지 그 사실을 알 방법이 없었다(응답 코드로만 나왔다).
        - **앱에서 지워진 발행물** — 마커는 서 있는데 문서가 없거나 삭제 표시가 붙었다.
          Studio 화면에는 여전히 "발행됨"으로 보이던 자리다.
        - 평가·플레이 수 — 낸 뒤에 무슨 일이 있었는지.
        """
        rows = []
        for work in self.graph.list_nodes(uid, "work"):
            for entry in self._live_publications(work):
                content_id = entry.get("content_id")
                doc = self.db.collection("contents_public").document(content_id).get()
                data = (doc.to_dict() or {}) if doc.exists else {}
                rows.append({
                    "work_node_id": work.get("node_id"),
                    "work_title": work.get("title", ""),
                    "content_id": content_id,
                    "publish_no": entry.get("publish_no"),
                    # 문서가 없는 것과 삭제 표시가 붙은 것을 나눈다 — 둘 다 "없는 것"이지만
                    # 앞은 사고이고 뒤는 작가가 앱에서 한 일이다.
                    "missing": not data,
                    "is_deleted": bool(data.get("is_deleted")),
                    "title": data.get("title", ""),
                    "is_registered": bool(data.get("is_registered")),
                    "is_published": bool(data.get("is_published")),
                    "is_adult": bool(data.get("is_adult")),
                    "copyright_hold": bool(data.get("copyright_hold")),
                    "copyright_note": data.get("copyright_note", ""),
                    "avg_rating": data.get("avg_rating", 0.0),
                    "rating_count": data.get("rating_count", 0),
                    "play_count": data.get("play_count", 0),
                })
        return rows

    def publish_diff(self, uid: str, work_node_id: str) -> dict:
        """발행 전에 무엇이 바뀌는지 보여준다 (부가 트랙 — 발행 전 diff).

        아직 한 번도 발행하지 않았으면 비교할 것이 없다 — 그건 오류가 아니라 "전부 새것"
        이고, 호출측이 그렇게 말할 수 있도록 `first_publish`로 답한다.
        """
        work = self.graph.get_node(uid, work_node_id)
        live = self._live_publications(work)
        if not live:
            return {"first_publish": True, "changes": []}

        content_id = live[-1]["content_id"]
        by_id, scene_bodies = self._gather(uid, work)
        pub = self.db.collection("contents_public").document(content_id).get().to_dict() or {}
        priv = self.db.collection("contents_private").document(content_id).get().to_dict() or {}
        from app.shared.context_storage import download_context
        published = download_context((priv.get("canon") or {}).get("source_url", ""))
        return {"first_publish": False, "content_id": content_id,
                "changes": diff_against_published(publish_meta(work), studio_source_text(work, by_id, scene_bodies),
                                                  pub, published)}

    def release(self, uid: str, work_node_id: str) -> dict:
        """해제 — A-4 마커를 내리고 Studio 연결을 끊는다 (결정 5).

        마커가 있는 동안 앱의 편집 경로는 403이다. 해제는 **편집권을 작가에게
        돌려주는 일**이고, 그래서 만료한 구독자도 할 수 있어야 한다(라우트가
        `require_studio_read`를 쓰는 이유).

        해제 뒤에 이 Work를 다시 발행하면 **새 content_id로 나간다.** 재발행 대상은
        살아 있는 이력에서 찾는데 해제가 그 이력을 닫기 때문이고, 그게 결정 5가 말하는
        "이후 신규 content_id 발행만 가능"이다. 옛 발행물은 그대로 남아 앱에서 편집된다.
        """
        work = self.graph.get_node(uid, work_node_id)
        live = self._live_publications(work)
        if not live:
            raise AppError("STUDIO_WORK_NOT_PUBLISHED")

        now = datetime.now(timezone.utc)
        released_ids = []
        for entry in live:
            content_id = entry["content_id"]
            # 마커만 내린다. 발행물의 내용·studio_meta는 남긴다 — 무엇에서 나왔는지는
            # 추적 정보(결정 11)이고, 연결이 끊겼다는 사실과 별개다.
            self.db.collection("contents_public").document(content_id).update(
                {"managed_by_studio": False, "updated_at": now})
            entry["released_at"] = now
            released_ids.append(content_id)

        history = (work.get("studio") or {}).get("published") or []
        self._write_studio_field(work, work_node_id, "published", history)
        # 경계 스냅샷 (결정 7) — release도 버전을 남기는 다섯 사건 중 하나다. 연결이
        # 끊긴 시점의 저작 상태가 남아야 나중에 무엇을 넘겼는지 알 수 있다.
        self.graph.create_version(uid, work_node_id, "release")
        logger.info(f"Studio link released: {released_ids} from work {work_node_id} by {uid}")
        return {"released": released_ids}

    def release_if_linked(self, uid: str, node_id: str) -> bool:
        """삭제 전에 부르는 자리 — 결정 5의 "프로젝트 삭제 시 자동 해제".

        마커를 남긴 채 Work 노드를 지우면 **마커를 내릴 주체가 사라진다.** 앱은 계속
        403을 내고 작가는 자기 작품을 영영 편집할 수 없다. 되돌릴 수 없는 상태라
        삭제 경로가 이 함수를 먼저 부른다.
        """
        node = self.graph.get_node(uid, node_id)
        if node.get("type") != "work" or not self._live_publications(node):
            return False
        self.release(uid, node_id)
        return True

    async def evaluate(self, uid: str, work_node_id: str) -> dict:
        """발행물 AI 평가 (발행 → 평가 → 등록의 두 번째 관문, 결정 3).

        점수 기준도 쿨다운도 여기서 다시 정하지 않는다 — content의 구현을 포트로 부른다.
        스튜디오가 자기 기준을 갖는 순간 앱과 답이 갈린다."""
        from app.shared.content_publishing import evaluate_content
        return await evaluate_content(self.db, uid, self._published_content_id(uid, work_node_id))

    def register(self, uid: str, work_node_id: str) -> dict:
        """작품등록(비공개). 60점 미달·부적합은 content 쪽 판정이 그대로 올라온다.

        **공개 전환은 여기 없다** — 발행 ≠ 공개(결정 28)이고, 공개는 앱의 동작이다."""
        from app.shared.content_publishing import register_content
        return register_content(self.db, uid, self._published_content_id(uid, work_node_id))

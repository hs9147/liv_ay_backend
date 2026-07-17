"""번역 초벌 생성 (I3) — 원문 우선, 번역은 파생물. 수동 오버라이드(기존 값) 보존.

story 발행·전자책에 쓰이는 표시 문자열 필드를 대상 locale로 AI 초벌 번역한다.
과금 (C10: AI 생성=보석): 대상 locale당 STUDIO_TRANSLATE_GEM_COST 선차감, 실패 시 환불.
"""
import json
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client

from app.core.errors import AppError
from app.domains.studio.services.node_service import StudioNodeService
from app.models.transaction import TransactionType

logger = logging.getLogger(__name__)

STUDIO_TRANSLATE_GEM_COST = 2  # 대상 locale 1개당 (스토리 전체)
_BATCH_CHAR_LIMIT = 6000

# 번역 대상: (노드 타입, *_i18n 필드) — 스키마 명세 §2의 표시 문자열
_FIELDS = {
    "story": ["title_i18n", "synopsis_i18n", "genre_i18n"],
    "world": ["name_i18n", "era_i18n", "description_i18n", "lore_text_i18n"],
    "scene": ["title_i18n", "summary_i18n", "text_i18n"],
    "event": ["name_i18n", "description_i18n"],
}
_LANG_NAME = {"en": "English", "ja": "日本語", "zh": "简体中文"}


def collect_missing(nodes: list[dict], story_node_id: str, primary: str, target: str) -> dict[str, str]:
    """대상 locale 값이 비어 있는 필드만 수집 — 기존 값(수동 오버라이드 포함)은 건드리지 않는다.
    키: "{node_id}::{field}", 값: 원문 텍스트. (순수 함수 — 단위 테스트 대상)"""
    missing: dict[str, str] = {}
    story_scoped = {story_node_id}
    for n in nodes:
        fields = _FIELDS.get(n.get("type") or "")
        if not fields:
            continue
        if n["type"] in ("scene", "event") and n.get("parent_id") not in story_scoped:
            continue
        if n["type"] == "story" and n["node_id"] != story_node_id:
            continue
        for field in fields:
            i18n = n.get(field) or {}
            source = (i18n.get(primary) or "").strip()
            if source and not (i18n.get(target) or "").strip():
                missing[f"{n['node_id']}::{field}"] = source
    return missing


def _chunks(items: dict[str, str]) -> list[dict[str, str]]:
    batches, current, size = [], {}, 0
    for key, text in items.items():
        if current and size + len(text) > _BATCH_CHAR_LIMIT:
            batches.append(current)
            current, size = {}, 0
        current[key] = text
        size += len(text)
    if current:
        batches.append(current)
    return batches


def _parse_json(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise AppError("STUDIO_TRANSLATE_PARSE_FAILED")
    return json.loads(text[start:end + 1])


class StudioTranslateService:
    def __init__(self, db: Client):
        self.db = db
        self.nodes = StudioNodeService(db)

    async def translate_story(self, uid: str, project_id: str, story_node_id: str,
                              targets: list[str]) -> dict:
        project = self.nodes._get_owned_project(uid, project_id)
        primary = project.get("primary_locale", "ko")
        targets = [t for t in targets if t != primary]
        if not targets:
            return {"translated": {}}
        nodes = [d.to_dict() for d in self.nodes._nodes_ref(project_id).stream()]
        story = next((n for n in nodes if n["node_id"] == story_node_id and n["type"] == "story"), None)
        if not story:
            raise AppError("STUDIO_NODE_NOT_FOUND")

        from app.shared.credit_engine import CreditEngine
        from app.shared.vertex_ai_service import VertexAIService
        credit = CreditEngine(self.db)
        credit.apply_gem(uid=uid, amount=-STUDIO_TRANSLATE_GEM_COST * len(targets),
                         rate=0, tx_type=TransactionType.STUDIO_TRANSLATE)
        vertex = VertexAIService()

        try:
            translated_count: dict[str, int] = {}
            updates: dict[str, dict] = {}  # node_id → {field → {locale: text}}
            for target in targets:
                missing = collect_missing(nodes, story_node_id, primary, target)
                translated_count[target] = len(missing)
                for batch in _chunks(missing):
                    prompt = (
                        f"다음 JSON의 값들을 {_LANG_NAME.get(target, target)}로 번역하라. "
                        "키는 그대로 두고 값만 번역한 JSON만 출력하라. 고유명사는 자연스럽게 음차하라.\n"
                        + json.dumps(batch, ensure_ascii=False)
                    )
                    raw, _cost = await vertex.generate_summary(prompt, max_output_tokens=8192, max_chars=0)
                    result = _parse_json(raw)
                    for key, value in result.items():
                        if key not in batch or not str(value).strip():
                            continue
                        node_id, field = key.split("::", 1)
                        updates.setdefault(node_id, {}).setdefault(field, {})[target] = str(value).strip()
        except AppError:
            from app.shared.credit_guard import refund_credit
            refund_credit(credit, uid, STUDIO_TRANSLATE_GEM_COST * len(targets), "gem",
                          TransactionType.STUDIO_TRANSLATE_REFUND)
            raise
        except Exception as e:
            from app.shared.credit_guard import refund_credit
            logger.error(f"Studio translate failed (uid={uid}): {e}")
            refund_credit(credit, uid, STUDIO_TRANSLATE_GEM_COST * len(targets), "gem",
                          TransactionType.STUDIO_TRANSLATE_REFUND)
            raise AppError("STUDIO_TRANSLATE_FAILED")

        now = datetime.now(timezone.utc)
        by_id = {n["node_id"]: n for n in nodes}
        batch_writer = self.db.batch()
        for node_id, fields in updates.items():
            node_updates: dict = {"updated_at": now}
            for field, locale_map in fields.items():
                merged = dict(by_id[node_id].get(field) or {})
                merged.update(locale_map)
                node_updates[field] = merged
            batch_writer.update(self.nodes._nodes_ref(project_id).document(node_id), node_updates)
        batch_writer.commit()
        self.nodes._touch_project(project_id)
        logger.info(f"Studio translate: {sum(translated_count.values())} fields for {project_id} by {uid}")
        return {"translated": translated_count}

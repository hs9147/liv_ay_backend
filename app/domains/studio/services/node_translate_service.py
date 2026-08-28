"""번역 초벌 (E3) — 작업물 translations 레이어. 소스 노드는 단일 언어(K5) 불변.

Work가 참조하는 노드들의 원문을 대상 locale로 AI 초벌 번역해 Supabase
`studio_work_translations`(007)에 locale당 한 행으로 저장한다(소스 노드엔 쓰지 않음).
Firestore work 문서에는 어떤 locale이 있는지(`translations_locales`)만 남는다.

**본문을 Firestore에 두면 안 된다.** 번역 대상에 씬 본문이 들어가므로 원문 3배가
work 문서 하나에 쌓여 1MiB 한도에서 쓰기가 거부된다 — 씬 본문을 Supabase로 뺀
이유(migration 004)를 이 레이어가 그대로 되돌리고 있었다.

과금(C10): 대상 locale당 STUDIO_TRANSLATE_GEM_COST 선차감, 실패 시 환불.
**저장까지가 try 안이다** — 예전에는 최종 쓰기가 밖에 있어서, 한도로 거부되면
보석은 빠지고 번역은 없는데 환불도 돌지 않았다.
기존 값(수동 오버라이드 포함)은 보존 — 비어 있는 필드만 번역.
"""
import json
import logging
from datetime import datetime, timezone

from google.cloud.firestore import DELETE_FIELD, Client

from app.core.errors import AppError
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.models.transaction import TransactionType

logger = logging.getLogger(__name__)

STUDIO_TRANSLATE_GEM_COST = 2  # 대상 locale 1개당
_BATCH_CHAR_LIMIT = 6000

# 번역 대상 필드 (단일 언어 원문). character는 static 하위.
_FIELDS = {
    "character": ["name", "intro"],
    "scene": ["text", "summary"],
    "event": ["name", "description"],
    "world": ["description", "lore_text"],
}
_LANG_NAME = {"en": "English", "ja": "日本語", "zh": "简体中文"}


def _read(node: dict, field: str):
    if node.get("type") == "character":
        return (node.get("static") or {}).get(field)
    return node.get(field)


def collect_missing(nodes: list[dict], existing: dict) -> dict[str, str]:
    """그 locale에 아직 없는 필드만 수집 — 기존 번역/수동값 보존 (순수 함수)."""
    missing: dict[str, str] = {}
    for n in nodes:
        for field in _FIELDS.get(n.get("type") or "", []):
            src = (_read(n, field) or "").strip()
            if src and not ((existing.get(n["node_id"]) or {}).get(field) or "").strip():
                missing[f"{n['node_id']}::{field}"] = src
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


class StudioNodeTranslateService:
    def __init__(self, db: Client, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)

    async def translate_work(self, uid: str, work_node_id: str, targets: list[str]) -> dict:
        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        targets = list(dict.fromkeys(targets))
        if not targets:
            return {"translated": {}}

        nodes = [self.graph.get_node(uid, r.get("node_id")) for r in work.get("refs") or []]

        # E8 용어집 = 번역의 용어 기준 (v3.0 §2.5 — 소스 공용 데이터). 작고 저빈도라 직접 주입.
        glossary_lines = [
            f"- {term.get('term')}: {term.get('definition') or ''}"
            for n in nodes if n.get("type") == "world"
            for term in (n.get("glossary") or []) if term.get("term")
        ]
        glossary_block = (
            "\n용어집(고유명사·세계관 용어는 반드시 이 목록의 표기·의미를 따르라):\n"
            + "\n".join(glossary_lines) + "\n"
        ) if glossary_lines else ""

        from app.shared.credit_engine import CreditEngine
        from app.shared.vertex_ai_service import VertexAIService
        credit = CreditEngine(self.db)
        credit.apply_gem(uid=uid, amount=-STUDIO_TRANSLATE_GEM_COST * len(targets),
                         rate=0, tx_type=TransactionType.STUDIO_TRANSLATE)
        vertex = VertexAIService()

        try:
            counts: dict[str, int] = {}
            for target in targets:
                tr_target = dict(self.graph.work_translation(uid, work_node_id, target))
                missing = collect_missing(nodes, tr_target)
                counts[target] = len(missing)
                for batch in _chunks(missing):
                    prompt = (
                        f"다음 JSON의 값들을 {_LANG_NAME.get(target, target)}로 번역하라. "
                        "키는 그대로 두고 값만 번역한 JSON만 출력하라. 고유명사는 자연스럽게 음차하라.\n"
                        + glossary_block
                        + json.dumps(batch, ensure_ascii=False))
                    raw, _cost = await vertex.generate_summary(prompt, max_output_tokens=8192, max_chars=0)
                    for key, value in _parse_json(raw).items():
                        if key not in batch or not str(value).strip():
                            continue
                        node_id, field = key.split("::", 1)
                        tr_target.setdefault(node_id, {})[field] = str(value).strip()
                self.graph.write_work_translation(uid, work_node_id, target, tr_target)

            # 옛 자리(`work.translations`)에 남아 있던 **다른** locale도 함께 옮긴다.
            # 이번에 번역한 것만 옮기고 필드를 지우면 나머지 locale이 사라진다.
            legacy = work.get("translations") or {}
            for locale, payload in legacy.items():
                if locale not in targets and payload:
                    self.graph.write_work_translation(uid, work_node_id, locale, payload)

            # 색인만 Firestore에. 옮긴 뒤 옛 필드는 지운다 — 남겨 두면 그 문서가
            # 계속 무겁고, 두 자리가 갈라진다.
            locales = sorted(set(work.get("translations_locales") or [])
                             | set(targets) | set(legacy))
            self.graph._ref(work_node_id).update({
                "translations_locales": locales,
                "translations": DELETE_FIELD,
                "updated_at": datetime.now(timezone.utc),
            })
        except Exception as e:
            from app.shared.credit_guard import refund_credit
            logger.error(
                f"Studio translate failed: {e}",
                extra={"op": "work.translate", "uid": uid, "node_id": work_node_id},
                exc_info=True,
            )
            refund_credit(credit, uid, STUDIO_TRANSLATE_GEM_COST * len(targets), "gem",
                          TransactionType.STUDIO_TRANSLATE_REFUND)
            raise e if isinstance(e, AppError) else AppError("STUDIO_TRANSLATE_FAILED")

        logger.info(f"Studio translate: {sum(counts.values())} fields for work {work_node_id} by {uid}")
        return {"translated": counts}

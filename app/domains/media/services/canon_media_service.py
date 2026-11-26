"""원작 인물의 초상화·목소리 — 장면에 처음 나올 때 한 번 만든다(canon character_id 기준).

저장: `contents_private/{content_id}/canon_media/{character_id}`
    {status: generating|ready|failed, image_url, voice: {gender, age_group, tone}, started_at, updated_at}
같은 인물을 여럿이 동시에 부르면 먼저 문서를 만든 쪽만 생성하고, 나머지는 지금 상태를 받는다.
생성 중 문서가 5분 넘게 멈춰 있으면(인스턴스가 죽은 경우) 다시 만든다.
비용은 플레이어에게 물리지 않는다(이미지 일일 한도만 센다).
"""
from datetime import datetime, timedelta, timezone
import logging
from typing import Awaitable, Callable

from app.core.errors import AppError, AppPermissionError
from app.domains.canon.build import Llm, default_llm, parse_json
from app.domains.canon.store import CanonStore

logger = logging.getLogger(__name__)

STALE = timedelta(minutes=5)
TONES = ("활발", "냉정", "다정", "병약", "차분", "거침", "고상", "신비")
AGES = ("아동", "청소년", "청년", "성인", "중년", "고령")

SYSTEM = """너는 소설 인물의 초상화와 목소리를 정하는 아트 디렉터다. 인물 카드와 작품 줄거리를 보고 JSON 하나를 낸다.
{"appearance": "English, one paragraph image prompt: a single character portrait, age, build, face, hair, clothing and armor appropriate to the era and faction, expression. No text, no background clutter.",
 "gender": "male|female",
 "age_group": "아동|청소년|청년|성인|중년|고령",
 "tone": "활발|냉정|다정|병약|차분|거침|고상|신비"}
작품의 시대와 문화(예: 후한 말 중국)를 옷차림에 반영한다."""

NEGATIVE = "text, watermark, multiple people, cropped head, deformed hands, lowres"

Paint = Callable[..., Awaitable[str]]   # (uid, content_id, positive, negative, style="anime") -> 이미지 URL
Charge = Callable[[str, int, str, str], dict]   # (uid, amount, tx_type, content_id)
REDRAW_GEM_COST = 1


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CanonMediaService:
    def __init__(self, db, store: CanonStore, paint: Paint, llm: Llm = default_llm,
                 count_quota: Callable[[str], None] | None = None, charge: Charge | None = None):
        self.db, self.store, self.paint, self.llm, self.count_quota = db, store, paint, llm, count_quota
        self.charge = charge

    def _ref(self, content_id: str, character_id: str):
        return (self.db.collection("contents_private").document(content_id)
                .collection("canon_media").document(character_id))

    def get_many(self, content_id: str, character_ids: list[str]) -> dict[str, dict]:
        out = {}
        for cid in character_ids:
            snap = self._ref(content_id, cid).get()
            if snap.exists:
                out[cid] = snap.to_dict() or {}
        return out

    def _claim(self, content_id: str, character_id: str) -> dict | None:
        """만들 차례면 None, 이미 있거나 남이 만드는 중이면 그 문서."""
        ref = self._ref(content_id, character_id)
        snap = ref.get()
        if snap.exists:
            doc = snap.to_dict() or {}
            started = doc.get("started_at")
            stale = doc.get("status") == "generating" and started and _now() - started > STALE
            if doc.get("status") in ("ready", "generating") and not stale:
                return doc
        try:
            if snap.exists:
                ref.set({"status": "generating", "started_at": _now()}, merge=True)
            else:
                ref.create({"status": "generating", "started_at": _now()})
        except Exception:      # 동시에 다른 요청이 먼저 만들었다(AlreadyExists)
            return (ref.get().to_dict() or {"status": "generating"})
        return None

    def _assert_owner(self, uid: str, content_id: str) -> None:
        pub = self.db.collection("contents_public").document(content_id).get()
        if not pub.exists or (pub.to_dict() or {}).get("author_uid") != uid:
            raise AppPermissionError("NOT_CONTENT_OWNER")

    async def _card(self, content_id: str, character_id: str) -> dict:
        card = next((c for c in await self.store.get("canon_characters", content_id)
                     if c["character_id"] == character_id), None)
        if card is None:
            raise AppError("CHARACTER_NOT_FOUND")
        return card

    async def _spec(self, content_id: str, card: dict) -> dict:
        overview = ((self.db.collection("contents_private").document(content_id).get().to_dict() or {})
                    .get("canon") or {}).get("overview", "")
        return parse_json(await self.llm(SYSTEM, (
            f"작품 줄거리: {overview[:1500]}\n\n인물: {card['name']}"
            f" (별칭: {', '.join(card.get('aliases') or [])})\n소속: {card.get('faction', '')}\n"
            f"소개: {card.get('description', '')}"), 1024))

    def portraits(self, uid: str, content_id: str, character_ids: list[str]) -> dict[str, str]:
        """작가가 창작 화면에서 보는 인물 초상화(만든 것만)."""
        self._assert_owner(uid, content_id)
        return {cid: d["image_url"] for cid, d in self.get_many(content_id, character_ids).items()
                if d.get("status") == "ready" and d.get("image_url")}

    async def redraw(self, uid: str, content_id: str, character_id: str, style: str = "anime") -> dict:
        """작가가 인물 초상화를 원하는 화풍으로 다시 그린다(1💎, 실패하면 돌려준다).
        목소리는 이미 정해졌으면 그대로 둔다 — 그림만 바꾼다."""
        self._assert_owner(uid, content_id)
        card = await self._card(content_id, character_id)
        if self.count_quota:
            self.count_quota(uid)
        if self.charge:
            self.charge(uid, -REDRAW_GEM_COST, "image_gen", content_id)
        try:
            spec = await self._spec(content_id, card)
            image_url = await self.paint(uid, content_id, (spec.get("appearance") or card["name"]).strip(),
                                         NEGATIVE, style=style)
        except Exception:
            if self.charge:
                self.charge(uid, REDRAW_GEM_COST, "image_gen_refund", content_id)
            raise
        ref = self._ref(content_id, character_id)
        old = (ref.get().to_dict() or {}) if ref.get().exists else {}
        voice = old.get("voice") or {
            "gender": spec.get("gender") if spec.get("gender") in ("male", "female") else "female",
            "age_group": spec.get("age_group") if spec.get("age_group") in AGES else "성인",
            "tone": spec.get("tone") if spec.get("tone") in TONES else "차분",
        }
        ref.set({"status": "ready", "image_url": image_url, "voice": voice, "updated_at": _now()}, merge=True)
        return {"character_id": character_id, "status": "ready", "image_url": image_url, "voice": voice,
                "gem_spent": REDRAW_GEM_COST}

    async def ensure(self, uid: str, content_id: str, character_id: str) -> dict:
        existing = self._claim(content_id, character_id)
        if existing is not None:
            return {"character_id": character_id, **{k: existing.get(k) for k in ("status", "image_url", "voice")}}
        ref = self._ref(content_id, character_id)
        try:
            card = await self._card(content_id, character_id)
            if self.count_quota:
                self.count_quota(uid)
            spec = await self._spec(content_id, card)
            voice = {
                "gender": spec.get("gender") if spec.get("gender") in ("male", "female") else "female",
                "age_group": spec.get("age_group") if spec.get("age_group") in AGES else "성인",
                "tone": spec.get("tone") if spec.get("tone") in TONES else "차분",
            }
            image_url = await self.paint(uid, content_id, (spec.get("appearance") or card["name"]).strip(), NEGATIVE)
        except Exception:
            ref.set({"status": "failed", "updated_at": _now()}, merge=True)
            raise
        doc = {"status": "ready", "image_url": image_url, "voice": voice, "updated_at": _now()}
        ref.set(doc, merge=True)
        return {"character_id": character_id, **{k: doc[k] for k in ("status", "image_url", "voice")}}


def build_service(db) -> CanonMediaService:
    """운영 배선: 기존 이미지 공급자로 그리고 GCS에 저장, 이미지 일일 한도를 센다."""
    from app.domains.canon.store import get_canon_store
    from app.domains.media.services.image_gen_service import ImageGenService
    from app.models.image import ImageStyle, ImageTarget
    from app.models.monitor import RequestType

    store = get_canon_store()
    if store is None:
        raise AppError("CANON_STORE_UNAVAILABLE")
    images = ImageGenService(db)

    async def paint(uid: str, content_id: str, positive: str, negative: str, style: str = "anime") -> str:
        raw = await images._call_provider(positive, negative, ImageTarget.CHARACTER, ImageStyle(style))
        return await images._save_to_storage(await images._load_from_url(raw), uid, content_id,
                                             ImageTarget.CHARACTER)

    from app.models.transaction import TransactionType

    def charge(uid: str, amount: int, tx: str, content_id: str) -> dict:
        return images.credit.apply_gem(uid=uid, amount=amount, rate=0, tx_type=TransactionType(tx),
                                       content_id=content_id)

    return CanonMediaService(db, store, paint,
                             count_quota=lambda uid: images.monitor.check_and_increment(uid, RequestType.IMAGE_GEN),
                             charge=charge)

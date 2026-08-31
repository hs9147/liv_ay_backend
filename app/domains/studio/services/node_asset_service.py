"""Studio 에셋 생성 — AI 이미지 → GCS → asset 노드 (스키마 명세 v3.0 §2.7).

과금 지점(C10): AI 생성 = 보석. credit_engine 선차감 → 실패 시 환불(NFR-1 서버 통제).
생성은 MEDIA_API_URL이 채워져 있으면 media-api에 넘기고, 비어 있으면 예전처럼
in-process로 만든다(③ media-api 분리 B단계).
에셋 원본은 studio_assets/{uid}/{node_id} 귀속. asset은 top-level 노드(owner 스코프).
"""
import logging

import httpx

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.internal_auth import call_internal
from app.domains.studio.services.node_graph_service import StudioNodeGraphService
from app.shared.media_storage import upload_bytes
from app.models.image import MAX_CHAR_REFS
from app.models.studio import StudioGraphNodeCreateRequest, StudioGraphNodeUpdateRequest
from app.models.transaction import TransactionType

logger = logging.getLogger(__name__)

STUDIO_ASSET_GEM_COST = 3  # 기존 SCENE_IMAGE_GEM_COST와 동일 단가

# media-api를 기다리는 시간. **studio-api 자신의 요청 타임아웃(300s)보다 짧아야 한다.**
# 여기서 자기 마감까지 기다리면, 느린 날 Cloud Run이 요청을 끊는 순간 아래 환불도
# 함께 죽는다 — 보석은 빠지고 그림은 없다. 저쪽 최악(콜드 스타트 + 프로바이더 120s)을
# 덮고도 환불이 돌 틈이 남는 값이다.
MEDIA_CALL_TIMEOUT = 180.0

_KIND_TO_TARGET = {
    "character_base": "character",
    "character_closeup": "closeup",
    "background": "background",
    "illustration": "scene",
    "thumbnail": "cover",
}


class StudioNodeAssetService:
    def __init__(self, db, sb=None):
        self.db = db
        self.graph = StudioNodeGraphService(db, sb)

    async def generate(self, uid: str, req) -> dict:
        from app.models.image import ImageStyle, ImageTarget
        from app.models.monitor import RequestType
        from app.shared.credit_engine import CreditEngine
        from app.shared.monitor_service import MonitorService

        MonitorService(self.db).check_and_increment(uid, RequestType.IMAGE_GEN)

        credit = CreditEngine(self.db)
        tx = credit.apply_gem(uid=uid, amount=-STUDIO_ASSET_GEM_COST, rate=0,
                              tx_type=TransactionType.STUDIO_ASSET_GEN)

        ref_urls = self._reference_images(uid, req.ref_node_ids)

        try:
            raw_url = await self._generate_image(
                req.prompt, req.negative_prompt,
                ImageTarget(_KIND_TO_TARGET[req.kind]), ImageStyle(req.style),
                ref_urls)
            data, content_type = await self._fetch_bytes(raw_url)
            node = self.graph.create_node(uid, StudioGraphNodeCreateRequest(type="asset", data={
                "kind": req.kind, "gcs_url": "", "mime": content_type, "bytes": len(data),
                "gen_meta": {"prompt": req.prompt, "style": req.style,
                             "ref_node_ids": list(req.ref_node_ids),
                             "credit_tx_id": tx.get("tx_id") or tx.get("transaction_id")},
            }))
            ext = "webp" if "webp" in content_type else "png"
            gcs_url = await upload_bytes(
                data, content_type, path=f"studio_assets/{uid}/{node['node_id']}.{ext}")
            node = self.graph.update_node(uid, node["node_id"], StudioGraphNodeUpdateRequest(
                base_updated_at=node["updated_at"], data={"gcs_url": gcs_url}))
            logger.info(f"Studio asset generated: {node['node_id']} ({req.kind}) by {uid}")
            return {**node, "gem_balance": tx["balance_after"]}
        except Exception as e:
            from app.shared.credit_guard import refund_credit
            logger.error(
                f"Studio asset generation failed: {e}",
                extra={"op": "asset.generate", "uid": uid, "kind": req.kind},
                exc_info=True,
            )
            refund_credit(credit, uid, STUDIO_ASSET_GEM_COST, "gem",
                          TransactionType.STUDIO_ASSET_GEN_REFUND)
            code = getattr(e, "code", None) or "GENERATION_FAILED"
            params = getattr(e, "params", {}) if getattr(e, "code", None) else {}
            raise AppError(code, **params)

    def _reference_images(self, uid: str, node_ids: list[str]) -> list[str]:
        """인물 노드 → 레퍼런스 그림 주소.

        **같은 인물이 컷마다 다른 얼굴로 나오지 않게 하는 수단**이고, VN이 클로즈업·
        표지에서 이미 쓰는 길이다(`image_gen_service`의 `ref_urls`).

        그림이 있는 자리가 둘이다. 스튜디오에서 붙인 것은 `static.base_image`(asset
        노드 id)이고, **이관해 온 인물은 `static.base_image_url`(외부 URL)만 들고
        온다** — 발행이 asset 노드를 되돌려 주지 않기 때문이다(node_import_service).
        둘 다 본다. 한쪽만 보면 이관한 작품에서 인물이 통째로 빠진다.
        """
        urls: list[str] = []
        for node_id in node_ids[:MAX_CHAR_REFS]:
            try:
                node = self.graph.get_node(uid, node_id)
            except Exception:
                continue          # 지워진 인물 하나가 그림 생성을 막지 않는다
            if node.get("type") != "character":
                continue
            static = node.get("static") or {}
            asset_id = static.get("base_image")
            if isinstance(asset_id, str) and asset_id:
                try:
                    asset = self.graph.get_node(uid, asset_id)
                    if asset.get("gcs_url"):
                        urls.append(asset["gcs_url"])
                        continue
                except Exception:
                    pass
            url = static.get("base_image_url")
            if isinstance(url, str) and url:
                urls.append(url)
        return urls

    async def _generate_image(self, prompt, negative_prompt, target, style, ref_urls=None) -> str:
        """그림 하나를 만들어 프로바이더 URL을 받는다.

        `MEDIA_API_URL`이 채워져 있으면 media-api에 넘긴다. 비어 있으면 예전처럼
        여기서 직접 만든다 — media-api를 띄우기 전에도, 로컬에서도 안 깨진다.
        **이 지연 임포트가 studio-api 이미지에 media 의존성을 붙들고 있는 것이다.**

        실패는 그대로 올린다. 위에서 보석을 이미 차감했고, 환불이 예외를 타고 돈다.
        """
        base = (get_settings().media_api_url or "").rstrip("/")
        if base:
            res = await call_internal(f"{base}/internal/generate-image", {
                "prompt": prompt, "negative_prompt": negative_prompt,
                "target": target.value, "style": style.value, "is_adult": False,
                "ref_urls": ref_urls or [],
            }, timeout=MEDIA_CALL_TIMEOUT)
            return res["url"]

        from app.domains.media.services.image_gen_service import ImageGenService

        return await ImageGenService(self.db)._call_provider(
            prompt, negative_prompt, target, style,
            ref_urls=ref_urls or None, is_adult=False)

    async def _fetch_bytes(self, url: str) -> tuple[bytes, str]:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content, resp.headers.get("content-type", "image/png")

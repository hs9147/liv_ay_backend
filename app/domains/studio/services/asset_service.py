"""Studio Asset Library — AI 이미지 생성 + GCS 귀속 + asset 노드 (FR-1.3).

과금 지점 (C10 확정): AI 생성 = 보석. credit_engine 선차감 → 실패 시 환불 (NFR-1 서버 통제).
Phase 1은 media 도메인의 provider 호출을 in-process로 사용한다 (③ media-api 분리 시 위임 전환).
에셋 원본은 studio_assets/{uid}/{pid}/ 귀속 — A-2 수명주기의 전제.
"""
import logging

import httpx

from app.core.errors import AppError
from app.domains.studio.services.node_service import StudioNodeService
from app.models.studio import StudioAssetGenerateRequest, StudioNodeCreateRequest
from app.models.transaction import TransactionType

logger = logging.getLogger(__name__)

STUDIO_ASSET_GEM_COST = 3  # 기존 SCENE_IMAGE_GEM_COST와 동일 단가

_KIND_TO_TARGET = {
    "character_base": "character",
    "character_closeup": "closeup",
    "background": "background",
    "illustration": "scene",
    "thumbnail": "cover",
}


class StudioAssetService:
    def __init__(self, db):
        self.db = db
        self.nodes = StudioNodeService(db)

    async def generate(self, uid: str, project_id: str, req: StudioAssetGenerateRequest) -> dict:
        self.nodes._get_owned_project(uid, project_id)

        # 무거운 미디어 의존성은 지연 임포트 (Phase 1 in-process 호출)
        from app.models.image import ImageStyle, ImageTarget
        from app.models.monitor import RequestType
        from app.domains.media.services.image_gen_service import ImageGenService
        from app.shared.credit_engine import CreditEngine
        from app.shared.monitor_service import MonitorService

        MonitorService(self.db).check_and_increment(uid, RequestType.IMAGE_GEN)

        credit = CreditEngine(self.db)
        tx = credit.apply_gem(
            uid=uid,
            amount=-STUDIO_ASSET_GEM_COST,
            rate=0,
            tx_type=TransactionType.STUDIO_ASSET_GEN,
        )

        image_svc = ImageGenService(self.db)
        try:
            raw_url = await image_svc._call_provider(
                req.prompt,
                req.negative_prompt,
                ImageTarget(_KIND_TO_TARGET[req.kind]),
                ImageStyle(req.style),
                is_adult=False,
            )
            data, content_type = await self._fetch_bytes(raw_url)
            node = self.nodes.create_node(uid, project_id, StudioNodeCreateRequest(
                type="asset",
                data={
                    "kind": req.kind,
                    "gcs_url": "",  # 업로드 후 채움 (노드 ID가 경로에 필요)
                    "mime": content_type,
                    "bytes": len(data),
                    "gen_meta": {"prompt": req.prompt, "style": req.style,
                                 "credit_tx_id": tx.get("tx_id") or tx.get("transaction_id")},
                },
            ))
            ext = "webp" if "webp" in content_type else "png"
            gcs_url = await image_svc._upload_bytes_to_storage(
                data, content_type,
                path=f"studio_assets/{uid}/{project_id}/{node['node_id']}.{ext}",
            )
            from app.models.studio import StudioNodeUpdateRequest
            node = self.nodes.update_node(uid, project_id, node["node_id"], StudioNodeUpdateRequest(
                base_updated_at=node["updated_at"], data={"gcs_url": gcs_url}))
            logger.info(f"Studio asset generated: {node['node_id']} ({req.kind}) by {uid}")
            return {**node, "gem_balance": tx["balance_after"]}
        except Exception as e:
            # 실패 시 환불 후 code/params 보존 재-raise (기존 handle_generation_failure 계보 —
            # contents_* 조회가 없는 studio 전용 경로)
            from app.shared.credit_guard import refund_credit
            logger.error(f"Studio asset generation failed (uid={uid}): {e}")
            refund_credit(credit, uid, STUDIO_ASSET_GEM_COST, "gem",
                          TransactionType.STUDIO_ASSET_GEN_REFUND)
            code = getattr(e, "code", None) or "GENERATION_FAILED"
            params = getattr(e, "params", {}) if getattr(e, "code", None) else {}
            raise AppError(code, **params)

    async def _fetch_bytes(self, url: str) -> tuple[bytes, str]:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content, resp.headers.get("content-type", "image/png")

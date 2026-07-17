"""StudioAssetService — 선차감·환불(NFR-1)과 노드 생성 검증."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.asset_service import STUDIO_ASSET_GEM_COST, StudioAssetService
from app.models.studio import StudioAssetGenerateRequest
from app.models.transaction import TransactionType
from tests.test_studio_node_service import PID, UID, FakeDB


@pytest.fixture
def db():
    db = FakeDB()
    db.collection("studio_projects").document(PID).set({
        "project_id": PID, "owner_uid": UID, "primary_locale": "ko",
        "node_count": {}, "updated_at": datetime.now(timezone.utc),
    })
    return db


REQ = StudioAssetGenerateRequest(kind="character_base", prompt="은발의 기사")


def _patches(provider_result=None, provider_error=None):
    image_svc = MagicMock()
    if provider_error:
        image_svc._call_provider = AsyncMock(side_effect=provider_error)
    else:
        image_svc._call_provider = AsyncMock(return_value="https://cdn/img.png")
    image_svc._upload_bytes_to_storage = AsyncMock(
        return_value="https://gcs/studio_assets/uid1/prj_test/nd_x.png")

    credit = MagicMock()
    credit.apply_gem.return_value = {"balance_after": 7, "tx_id": "tx_1"}

    monitor = MagicMock()
    return (
        patch("app.domains.media.services.image_gen_service.ImageGenService", return_value=image_svc),
        patch("app.shared.credit_engine.CreditEngine", return_value=credit),
        patch("app.shared.monitor_service.MonitorService", return_value=monitor),
        patch("app.shared.credit_guard.refund_credit") ,
        patch.object(StudioAssetService, "_fetch_bytes",
                     AsyncMock(return_value=(b"imgdata", "image/png"))),
        credit,
        image_svc,
    )


@pytest.mark.asyncio
async def test_generate_charges_then_creates_asset_node(db):
    p1, p2, p3, p4, p5, credit, image_svc = _patches()
    with p1, p2, p3, p4 as refund, p5:
        node = await StudioAssetService(db).generate(UID, PID, REQ)

    credit.apply_gem.assert_called_once()
    assert credit.apply_gem.call_args.kwargs["amount"] == -STUDIO_ASSET_GEM_COST
    assert credit.apply_gem.call_args.kwargs["tx_type"] == TransactionType.STUDIO_ASSET_GEN
    refund.assert_not_called()

    assert node["gcs_url"].startswith("https://gcs/studio_assets/")
    assert node["gem_balance"] == 7
    # 업로드 경로가 studio_assets/{uid}/{pid}/{node_id} 귀속인지 (A-2 전제)
    upload_path = image_svc._upload_bytes_to_storage.call_args.kwargs["path"]
    assert upload_path.startswith(f"studio_assets/{UID}/{PID}/nd_")
    # asset 노드가 실제로 저장됨
    nodes = db.collection("studio_projects").document(PID).collection("nodes").docs
    assert len(nodes) == 1 and list(nodes.values())[0]["kind"] == "character_base"


@pytest.mark.asyncio
async def test_generate_failure_refunds_and_preserves_code(db):
    p1, p2, p3, p4, p5, credit, _ = _patches(provider_error=AppError("SAFETY_POLICY_REJECTED"))
    with p1, p2, p3, p4 as refund, p5:
        with pytest.raises(AppError) as e:
            await StudioAssetService(db).generate(UID, PID, REQ)

    assert e.value.code == "SAFETY_POLICY_REJECTED"
    refund.assert_called_once()
    assert refund.call_args.args[2] == STUDIO_ASSET_GEM_COST
    assert refund.call_args.args[4] == TransactionType.STUDIO_ASSET_GEN_REFUND
    # 실패 시 노드가 남지 않는다
    assert db.collection("studio_projects").document(PID).collection("nodes").docs == {}

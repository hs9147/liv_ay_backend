"""StudioNodeAsset — AI 이미지 → asset 노드 (보석 선차감/환불). 외부 의존 mock."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.errors import AppError
from app.domains.studio.services.node_asset_service import (
    STUDIO_ASSET_GEM_COST,
    StudioNodeAssetService,
)
from app.models.studio import StudioAssetGenerateRequest

from tests.test_studio_node_graph_service import FakeDB, FakeSupabase

UID = "uid1"
REQ = StudioAssetGenerateRequest(kind="background", prompt="달빛 성", style="anime")


@pytest.fixture
def svc():
    return StudioNodeAssetService(FakeDB(), FakeSupabase())


def _patches(provider_side_effect=None):
    """외부 의존 mock 컨텍스트 다발."""
    apply_gem = MagicMock(return_value={"tx_id": "tx1", "balance_after": 97})
    refund = MagicMock()
    call_provider = AsyncMock(side_effect=provider_side_effect, return_value="http://img")
    upload = AsyncMock(return_value="https://gcs/studio_assets/uid1/nd_x.png")
    monitor = MagicMock()
    monitor.return_value.check_and_increment = MagicMock()
    credit = MagicMock()
    credit.return_value.apply_gem = apply_gem
    image = MagicMock()
    image.return_value._call_provider = call_provider
    return {
        "monitor": patch("app.shared.monitor_service.MonitorService", monitor),
        "credit": patch("app.shared.credit_engine.CreditEngine", credit),
        "image": patch("app.domains.media.services.image_gen_service.ImageGenService", image),
        # 저장은 media가 아니라 shared다 — 여기서 바로 부른다.
        "upload": patch("app.domains.studio.services.node_asset_service.upload_bytes", upload),
        "refund": patch("app.shared.credit_guard.refund_credit", refund),
    }, apply_gem, refund


def test_generate_charges_gem_and_creates_asset_node(svc):
    patches, apply_gem, refund = _patches()
    with patches["monitor"], patches["credit"], patches["image"], patches["upload"], \
         patches["refund"], \
         patch.object(StudioNodeAssetService, "_fetch_bytes",
                      AsyncMock(return_value=(b"imgbytes", "image/png"))):
        out = asyncio.run(svc.generate(UID, REQ))

    # 보석 선차감 (음수 amount, STUDIO_ASSET_GEN)
    assert apply_gem.call_args.kwargs["amount"] == -STUDIO_ASSET_GEM_COST
    refund.assert_not_called()
    # asset 노드 생성 + gcs_url·gen_meta 기록
    assert out["type"] == "asset" and out["kind"] == "background"
    assert out["gcs_url"].startswith("https://gcs/") and out["bytes"] == len(b"imgbytes")
    assert out["gen_meta"]["credit_tx_id"] == "tx1" and out["gem_balance"] == 97
    assert svc.graph.list_nodes(UID, "asset")[0]["node_id"] == out["node_id"]


def test_generation_failure_refunds(svc):
    patches, apply_gem, refund = _patches(provider_side_effect=RuntimeError("provider down"))
    with patches["monitor"], patches["credit"], patches["image"], patches["refund"]:
        with pytest.raises(AppError) as e:
            asyncio.run(svc.generate(UID, REQ))
    assert e.value.code == "GENERATION_FAILED"
    # 실패 → 환불 호출, asset 노드 미생성
    refund.assert_called_once()
    assert svc.graph.list_nodes(UID, "asset") == []

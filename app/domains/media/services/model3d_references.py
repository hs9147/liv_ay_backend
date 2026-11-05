"""이미지·비디오가 공유하는 승인된 3D 참조 선택. 선택 자체는 생성 비용이 없다."""
import asyncio
import logging

from app.core.config import get_settings
from app.core.errors import AppError
from app.domains.media.services.model3d_service import BINDINGS, binding_id

logger = logging.getLogger(__name__)


async def character_references(db, content_id: str, characters: list[dict], mode="auto"):
    if mode not in ("auto", "image", "model3d"):
        raise AppError("MODEL3D_INVALID_REFERENCE_MODE")
    enabled = get_settings().model3d_references_enabled
    if mode == "model3d" and not enabled:
        raise AppError("MODEL3D_DISABLED")
    bindings = {}
    if mode != "image" and enabled and characters:
        refs = [db.collection(BINDINGS).document(binding_id(content_id, c["character_id"]))
                for c in characters]
        try:
            snapshots = await asyncio.to_thread(lambda: list(db.get_all(refs)))
            bindings = {doc.id: doc.to_dict() for doc in snapshots if doc.exists}
        except Exception as exc:
            if mode == "model3d":
                raise AppError("MODEL3D_REFERENCES_UNAVAILABLE") from exc
            logger.warning("3D reference lookup unavailable; using character images")
    urls, used_models = [], []
    for char in characters:
        closeup = "front" in (char.get("position") or "").lower()
        original = (char.get("closeup_image_url") or char.get("base_image_url")) if closeup else char.get("base_image_url")
        binding = bindings.get(binding_id(content_id, char.get("character_id", "")), {})
        valid = binding.get("source_image_url") == char.get("base_image_url") and binding.get("approved_at")
        url = None
        if valid:
            view = binding.get("front_view", "front")
            renders = binding.get("renders") or {}
            # front/rear는 화면 안 위치다. 얼굴 방향은 승인한 front_view를 쓴다.
            url = (renders.get(view + "_closeup") if closeup else None) or renders.get(view)
            if url:
                used_models.append(binding["job_id"])
        if mode == "model3d" and not url:
            raise AppError("MODEL3D_REFERENCE_REQUIRED", character_id=char.get("character_id"))
        if url or original:
            urls.append(url or original)
    return urls, list(dict.fromkeys(used_models))

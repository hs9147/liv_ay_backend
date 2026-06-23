"""
배경 이미지 풀 서비스 - 멀티플레이 장면 배경 캐싱.

배경 이미지 풀:
  - (era, location, style) 조합으로 색인된 캐시
  - 장면 생성 시 풀에서 조회하여 사용
  - 생성된 이미지 자동 저장
"""
import logging
from datetime import datetime, timezone
from typing import Optional
from google.cloud.firestore import Client
from app.models.image import ImageStyle

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class BackgroundImagePoolService:
    """배경 이미지 풀 캐시 관리."""

    def __init__(self, db: Client):
        self.db = db

    def _pool_key(self, era: str, location: str, style: ImageStyle) -> str:
        """(era, location, style) → Firestore 문서 ID."""
        # Firestore 문서 ID에서 특수 문자 제거 (/, \\)
        safe_era = (era or "").replace("/", "_").replace("\\", "_")[:100]
        safe_location = (location or "").replace("/", "_").replace("\\", "_")[:100]
        safe_style = style.value if style else "default"
        key = f"{safe_era}_{safe_location}_{safe_style}"
        return key or "default"

    def get_image_url(self, era: str, location: str, style: ImageStyle) -> Optional[str]:
        """풀에서 배경 이미지 조회.

        반환: 이미지 URL (없으면 None)
        """
        try:
            key = self._pool_key(era, location, style)
            doc = self.db.collection("background_image_pool").document(key).get()
            if doc.exists:
                data = doc.to_dict() or {}
                return data.get("image_url")
        except Exception as e:
            logger.warning(f"Failed to get background image from pool: {e}")
        return None

    def add_image_to_pool(
        self,
        era: str,
        location: str,
        style: ImageStyle,
        image_url: str,
    ) -> bool:
        """풀에 배경 이미지 저장.

        반환: 성공 여부
        """
        try:
            key = self._pool_key(era, location, style)
            self.db.collection("background_image_pool").document(key).set({
                "era": era,
                "location": location,
                "style": style.value,
                "image_url": image_url,
                "created_at": _now(),
                "updated_at": _now(),
            }, merge=True)
            logger.info(f"Added background image to pool: {key}")
            return True
        except Exception as e:
            logger.warning(f"Failed to add background image to pool: {e}")
            return False

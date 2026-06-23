"""
배경 이미지 풀 서비스 - 멀티플레이 장면 배경 캐싱 및 생성.

배경 이미지 풀:
  - (era, location, style) 조합으로 색인된 캐시
  - 백그라운드 프로세스로 미리 생성
  - 장면 생성 시 풀에서 조회하여 사용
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

    def mark_needed(self, era: str, location: str, style: ImageStyle) -> bool:
        """생성이 필요한 조합으로 표시 (백그라운드 프로세스용).

        반환: 성공 여부
        """
        try:
            key = self._pool_key(era, location, style)
            doc = self.db.collection("background_image_pool").document(key).get()

            # 이미 이미지가 있으면 표시하지 않음
            if doc.exists and doc.to_dict().get("image_url"):
                return True

            # 생성 요청으로 표시
            self.db.collection("background_image_pool").document(key).set({
                "era": era,
                "location": location,
                "style": style.value,
                "needed": True,
                "marked_at": _now(),
            }, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Failed to mark background image as needed: {e}")
            return False

    def get_pending_generations(self, limit: int = 10) -> list[dict]:
        """생성이 필요한 이미지 조합 조회.

        반환: (era, location, style, key) 튜플 리스트
        """
        try:
            docs = self.db.collection("background_image_pool").where(
                "needed", "==", True
            ).limit(limit).stream()

            result = []
            for doc in docs:
                data = doc.to_dict() or {}
                result.append({
                    "key": doc.id,
                    "era": data.get("era", ""),
                    "location": data.get("location", ""),
                    "style": ImageStyle(data.get("style", "game_scene")),
                })
            return result
        except Exception as e:
            logger.warning(f"Failed to get pending background generations: {e}")
            return []

    def clear_needed_flag(self, key: str) -> bool:
        """생성 완료 후 needed 플래그 제거.

        반환: 성공 여부
        """
        try:
            self.db.collection("background_image_pool").document(key).update({
                "needed": False,
                "updated_at": _now(),
            })
            return True
        except Exception as e:
            logger.warning(f"Failed to clear needed flag: {e}")
            return False

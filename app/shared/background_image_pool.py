"""
배경 이미지 풀 서비스 - 콘텐츠와 무관한 글로벌 배경 이미지 캐시.

배경 이미지 풀:
  - (era, location, style, time_period) 조합으로 색인 (content_id 미포함 → 공용 사용)
  - 모든 콘텐츠가 같은 era/location/style/time_period 조합 이미지 공유
  - 장면 생성 시 풀에서 조회하여 사용
  - 생성 중복 방지 (in-progress 플래그)
  - 생성된 이미지 자동 저장

**media가 아니라 shared에 있다.** 이 파일에는 AI가 없다 — Firestore 문서를 키로
읽고 쓰는 캐시일 뿐이고, 키에 content_id가 없는 것부터가 "어느 도메인의 것도
아니다"라는 뜻이다. 채우는 쪽(생성)은 media의 일이지만 **꺼내 보는 쪽은 game이고**,
그것 때문에 game이 media 서비스를 통째로 import하고 있었다. 조회 한 줄 때문에
멀티플레이가 이미지 생성 의존성(replicate·Pillow·google-genai)을 지고 다녔다.
의존은 media → shared ← game 으로 갈라진다.
"""
import logging
from datetime import datetime, timezone
from typing import Optional
from google.cloud.firestore import Client
from app.models.image import ImageStyle

logger = logging.getLogger(__name__)

# 생성 진행 중 타임아웃 (초)
GENERATION_TIMEOUT_SECONDS = 300


def _now() -> datetime:
    return datetime.now(timezone.utc)


class BackgroundImagePoolService:
    """배경 이미지 풀 캐시 관리."""

    def __init__(self, db: Client):
        self.db = db

    def _pool_key(self, era: str, location: str, style: ImageStyle, time_period: str = "day") -> str:
        """(era, location, style, time_period) → Firestore 문서 ID."""
        # Firestore 문서 ID에서 특수 문자 제거 (/, \\)
        safe_era = (era or "").replace("/", "_").replace("\\", "_")[:100]
        safe_location = (location or "").replace("/", "_").replace("\\", "_")[:100]
        safe_style = style.value if style else "default"
        safe_tp = (time_period or "day")[:20]
        key = f"{safe_era}_{safe_location}_{safe_style}_{safe_tp}"
        return key or "default"

    def get_image_url(self, era: str, location: str, style: ImageStyle, time_period: str = "day") -> Optional[str]:
        """풀에서 배경 이미지 조회 (생성 중 상태 확인 포함).

        반환:
          - 완성된 이미지 URL
          - None (없음, 생성 준비 또는 생성 중)
        """
        try:
            key = self._pool_key(era, location, style, time_period)
            doc = self.db.collection("background_image_pool").document(key).get()
            if doc.exists:
                data = doc.to_dict() or {}
                # 완성된 이미지가 있으면 반환
                if data.get("image_url"):
                    return data.get("image_url")
                # 생성 중이면 None 반환 (중복 생성 방지)
                if data.get("in_progress"):
                    logger.info(f"Background image generation in progress: {key}")
                    return None
        except Exception as e:
            logger.warning(f"Failed to get background image from pool: {e}")
        return None

    def mark_generating(self, era: str, location: str, style: ImageStyle, time_period: str = "day") -> bool:
        """생성 시작 시 in_progress 표시 (중복 생성 방지).

        반환: 성공 여부
        """
        try:
            key = self._pool_key(era, location, style, time_period)
            doc = self.db.collection("background_image_pool").document(key).get()

            if doc.exists:
                data = doc.to_dict() or {}
                # 이미 완성된 이미지가 있으면 표시하지 않음
                if data.get("image_url"):
                    return False
                # 생성 중이고 타임아웃이 아니면 표시하지 않음
                if data.get("in_progress"):
                    in_progress_at = data.get("in_progress_at")
                    if in_progress_at:
                        elapsed = (_now() - in_progress_at).total_seconds()
                        if elapsed < GENERATION_TIMEOUT_SECONDS:
                            logger.warning(f"Generation already in progress: {key}")
                            return False

            # 생성 중 표시
            self.db.collection("background_image_pool").document(key).set({
                "era": era,
                "location": location,
                "style": style.value,
                "time_period": time_period,
                "in_progress": True,
                "in_progress_at": _now(),
            }, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Failed to mark generation in progress: {e}")
            return False

    def add_image_to_pool(
        self,
        era: str,
        location: str,
        style: ImageStyle,
        image_url: str,
        time_period: str = "day",
    ) -> bool:
        """풀에 배경 이미지 저장 (in_progress 플래그 제거).

        반환: 성공 여부
        """
        try:
            key = self._pool_key(era, location, style, time_period)
            self.db.collection("background_image_pool").document(key).set({
                "era": era,
                "location": location,
                "style": style.value,
                "time_period": time_period,
                "image_url": image_url,
                "in_progress": False,
                "created_at": _now(),
                "updated_at": _now(),
            }, merge=True)
            logger.info(f"Added background image to pool: {key}")
            return True
        except Exception as e:
            logger.warning(f"Failed to add background image to pool: {e}")
            return False

    def clear_generating(self, era: str, location: str, style: ImageStyle, time_period: str = "day") -> bool:
        """생성 실패 시 in_progress 스텁 제거 (완성된 이미지는 보존).

        반환: 성공 여부
        """
        try:
            key = self._pool_key(era, location, style, time_period)
            doc_ref = self.db.collection("background_image_pool").document(key)
            doc = doc_ref.get()
            # 이미지가 없는(생성 중이던) 문서만 삭제 — 캐시된 이미지는 건드리지 않음
            if doc.exists and not (doc.to_dict() or {}).get("image_url"):
                doc_ref.delete()
            return True
        except Exception as e:
            logger.warning(f"Failed to clear generating flag: {e}")
            return False

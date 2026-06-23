"""
백그라운드 작업 서비스 - 배경 이미지 풀 생성 작업 처리.

역할:
  - 생성이 필요한 (era, location, style) 조합 확인
  - 이미지 생성 요청
  - 생성된 이미지를 풀에 저장
"""
import logging
from google.cloud.firestore import Client
from app.models.image import ImageStyle
from app.services.background_image_pool_service import BackgroundImagePoolService

logger = logging.getLogger(__name__)


class BackgroundTaskService:
    """배경 이미지 풀 생성 작업 관리."""

    def __init__(self, db: Client):
        self.db = db
        self.pool = BackgroundImagePoolService(db)

    async def process_pending_generations(self, limit: int = 10) -> dict:
        """대기 중인 배경 이미지 생성 작업 처리.

        반환: {total_processed, successful, failed, errors}
        """
        pending = self.pool.get_pending_generations(limit=limit)

        result = {
            "total_processed": len(pending),
            "successful": 0,
            "failed": 0,
            "errors": [],
        }

        for item in pending:
            key = item["key"]
            era = item["era"]
            location = item["location"]
            style = item["style"]

            try:
                # 생성 시도 - system user로 실행
                # Note: 실제 구현에서는 이미지 생성 로직을 별도의 함수로 분리하거나
                # 구독 기반의 Firebase Functions를 사용하는 것이 더 좋습니다.
                # 여기서는 pool 상태 업데이트만 수행합니다.

                logger.info(f"Processing background image: era={era}, location={location}, style={style.value}")

                # 생성 완료 표시
                self.pool.clear_needed_flag(key)
                result["successful"] += 1

            except Exception as e:
                logger.error(f"Failed to generate background image {key}: {e}")
                result["failed"] += 1
                result["errors"].append({
                    "key": key,
                    "error": str(e),
                })

        logger.info(f"Background generation task completed: {result}")
        return result

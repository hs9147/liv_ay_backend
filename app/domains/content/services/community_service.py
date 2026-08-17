"""community 열람 — 작가 페이지·작품 페이지 (universe 결정 21).

**읽기 전용이고, `contents_public`만 읽는다.** 게임 페이로드(`context`·`characters`·
`events`)는 private 문서에 있으므로, 이 서비스가 그쪽을 열지 않는 한 열람 화면으로
새어 나갈 수 없다 — 필드를 골라 빼는 것보다 **아예 다른 문서를 보는 것**이 강한 보장이다.

결정 32: 같은 스키마를 읽는 표면은 구현을 하나만 둔다. 여기가 그 하나이고, 어느 배포
단위가 서비스할지는 entrypoint가 정한다. `ContentDetail`(주석 그대로 "게임 시작용 상세
응답")을 재사용하지 않는 이유도 같다 — 그건 플레이 시작용 페이로드지 열람 투영이 아니다.

성인 콘텐츠는 여기서 제외한다. 앱에는 이미 성인 인증을 거치는 경로가 있고, 그 판정을
여기서 다시 구현하면 같은 규칙의 두 번째 사본이 생긴다(결정 32가 막는 것). 커뮤니티에
성인 콘텐츠를 실으려면 그 경로를 여기 연결해야 하며, 그때까지는 빠져 있는 것이 맞다.
"""
import logging

from google.cloud.firestore import Client
from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.errors import AppError

logger = logging.getLogger(__name__)

PUBLIC = "contents_public"

# 열람 화면이 쓰는 것만. 게임 상태·멀티플레이 설정은 여기 없다.
def _projection(doc: dict) -> dict:
    return {
        "content_id": doc.get("content_id"),
        "title": doc.get("title", ""),
        "synopsis": doc.get("synopsis", ""),
        "thumbnail_url": doc.get("thumbnail_url"),
        "author_uid": doc.get("author_uid"),
        "author_nickname": doc.get("author_nickname", ""),
        "avg_rating": doc.get("avg_rating", 0.0),
        "rating_count": doc.get("rating_count", 0),
        "play_count": doc.get("play_count", 0),
        "created_at": doc.get("created_at"),
        # 결정 22: 공식/2차 창작 출처를 community에 명시한다. 아직 발행 경로가 이 값을
        # 채우지 않으므로 대개 None이고, 그건 "출처 미상"이 아니라 "원작자 공식"이 기본이라는
        # 뜻이다 — 2차 창작 경로(D-g)가 열릴 때 그쪽이 채운다.
        "origin": doc.get("origin"),
    }


def _is_browsable(doc: dict) -> bool:
    return bool(doc.get("is_published")) and not doc.get("is_deleted") and not doc.get("is_adult")


class CommunityService:
    def __init__(self, db: Client):
        self.db = db

    def author_page(self, author_uid: str, limit: int = 50) -> dict:
        """작가 페이지 — 그 작가가 공개한 작품들.

        작품이 하나도 없어도 404가 아니다. 발행을 내린 작가와 존재하지 않는 작가를
        구분할 수 없기 때문이고, 빈 페이지는 그 자체로 맞는 답이다.
        """
        query = self.db.collection(PUBLIC).where(
            filter=FieldFilter("author_uid", "==", author_uid))

        works = []
        nickname = ""
        for doc in query.stream():
            data = doc.to_dict() or {}
            if not _is_browsable(data):
                continue
            nickname = nickname or data.get("author_nickname", "")
            works.append(_projection(data))

        works.sort(key=lambda w: w["created_at"] or "", reverse=True)
        return {
            "author_uid": author_uid,
            "nickname": nickname,
            "work_count": len(works),
            "works": works[:limit],
        }

    def work_page(self, content_id: str) -> dict:
        """작품 페이지 — 읽는 사람이 보는 면.

        공개되지 않은 작품은 **없는 것으로 답한다.** 비공개 작품의 존재를 확인시켜 주는
        응답은 비공개가 아니다 — 보드게임 패키지 읽기와 같은 판단이다.
        """
        doc = self.db.collection(PUBLIC).document(content_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data or not _is_browsable(data):
            raise AppError("CONTENT_NOT_FOUND")

        return {
            **_projection(data),
            "era": data.get("era", ""),
            "background_description": data.get("background_description", ""),
        }

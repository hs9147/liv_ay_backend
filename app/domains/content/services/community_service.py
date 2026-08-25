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
        # 생성형 AI 표시의 근거. 목록에도 실어야 한다 — 작품 페이지에서만 말하면
        # 목록에서 고를 때는 모르고 고르게 된다(전자책과 같은 판단).
        "ai_provenance": doc.get("ai_provenance") or {},
    }


def is_browsable(doc: dict) -> bool:
    """플랫폼이 "목록에 보인다"고 보는 조건. **이 규칙의 이름 있는 자리는 여기 하나다.**

    `content_service.get_content_list`가 같은 규칙을 Firestore 질의로 인라인해 두고 있다
    (`is_registered == True`, `is_deleted == False`, 비성인). 그쪽이 출시 리비전에 들어가
    있어 지금 건드리지 않지만, **출시 후 이 함수를 쓰도록 모으는 것이 남은 일**이다.
    같은 스키마에 판정이 둘이면 그게 결정 32가 막는 상태다.

    `is_published`가 아니라 `is_registered`인 것에 주의하라. 등록(register)이 목록에
    올라가는 단계이고, 퍼블리시(publish)는 creator 등급과 평가 점수를 더 요구하는
    상위 단계라 featured·trending에만 추가로 걸린다. 여기서 `is_published`를 쓰면
    community가 앱 목록보다 좁은 답을 내놓는다 — 더 안전한 것이 아니라 **다른 답**이고,
    한 스키마에 답이 둘인 것이 문제다.
    """
    return (
        bool(doc.get("is_registered"))
        and not doc.get("is_deleted")
        and not doc.get("is_adult")
    )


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
            if not is_browsable(data):
                continue
            nickname = nickname or data.get("author_nickname", "")
            works.append(_projection(data))

        works.sort(key=lambda w: w["created_at"] or "", reverse=True)

        # **네 축을 다 모은다**(총괄 확정 2026-08). 전에는 `contents_public`만 읽어서,
        # 작가가 전자책·웹툰·쇼츠를 공개해도 자기 페이지에는 안 나왔다 — 독자가 작가를
        # 눌러 들어가면 그 작가가 낸 것의 일부만 보였다.
        #
        # 컬렉션을 넷으로 갈라 둔 것은 목록 조회가 서로의 content_id를 자기 것으로
        # 착각하지 않게 하려는 것이고(각 서비스 서문), 그 판단은 그대로다. 합치는 것은
        # **여기 한 자리**이고 축은 축대로 남는다 — 화면이 축마다 다르게 열기 때문이다.
        from app.domains.content.services.comic_service import ComicService
        from app.domains.content.services.ebook_service import EbookService
        from app.domains.content.services.reel_service import ReelService

        ebooks = EbookService(self.db).by_author(author_uid, limit)
        comics = ComicService(self.db).by_author(author_uid, limit)
        reels = ReelService(self.db).by_author(author_uid, limit)

        # 닉네임은 어느 축에서 와도 같은 사람의 것이다. VN이 하나도 없는 작가도
        # 이름이 있어야 한다 — 없으면 제목만 있는 페이지가 된다.
        for axis in (ebooks, comics, reels):
            if nickname:
                break
            nickname = next((w.get("author_nickname", "") for w in axis if w.get("author_nickname")), "")

        return {
            "author_uid": author_uid,
            "nickname": nickname,
            # 네 축을 합한 수다. 한 축만 세면 "작품 3" 옆에 10개가 보인다.
            "work_count": len(works) + len(ebooks) + len(comics) + len(reels),
            "works": works[:limit],
            "ebooks": ebooks,
            "comics": comics,
            "reels": reels,
        }

    def browse(self, limit: int = 50) -> list[dict]:
        """커뮤니티 탭 랜딩 — 작가 지정 없이 공개된 작품을 최신순으로.

        `author_page`와 판정(`is_browsable`)·정렬·투영이 전부 같다. 다른 것은 질의
        하나뿐이다: `author_uid` 없이 `is_registered`로만 좁힌다. 여기서 판정을
        새로 쓰면 그게 결정 32가 막는 상태 — 같은 스키마에 목록 구현이 둘 생긴다.
        """
        query = self.db.collection(PUBLIC).where(
            filter=FieldFilter("is_registered", "==", True))

        works = []
        for doc in query.stream():
            data = doc.to_dict() or {}
            if is_browsable(data):
                works.append(_projection(data))

        works.sort(key=lambda w: w["created_at"] or "", reverse=True)
        return works[:limit]

    def work_page(self, content_id: str) -> dict:
        """작품 페이지 — 읽는 사람이 보는 면.

        공개되지 않은 작품은 **없는 것으로 답한다.** 비공개 작품의 존재를 확인시켜 주는
        응답은 비공개가 아니다 — 보드게임 패키지 읽기와 같은 판단이다.
        """
        doc = self.db.collection(PUBLIC).document(content_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if not data or not is_browsable(data):
            raise AppError("CONTENT_NOT_FOUND")

        return {
            **_projection(data),
            "era": data.get("era", ""),
            "background_description": data.get("background_description", ""),
        }

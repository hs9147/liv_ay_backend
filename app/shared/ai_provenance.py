"""생성형 AI 산출물 표시의 근거 필드 — **정의는 여기 하나다.**

두 경로가 같은 필드를 쓴다: Studio 발행(노드를 훑어 계산)과 앱 생성(그때그때 축을
켠다). 축 이름이 두 자리에서 갈리면 소비 표면은 한쪽만 읽게 되고, 표시가 조용히
빠진다 — 결정 32가 막는 상태의 표시 의무판이다.

**증명 가능한 것만 켠다.** 켜지 않은 축은 "아니다"가 아니라 "근거가 없다"이고,
표시 문구는 그 구분을 반영해야 한다(§11 운영 전 체크리스트).
"""
from google.cloud.firestore import Client

FIELD = "ai_provenance"
PUBLIC = "contents_public"

# 이미지가 AI 산출물이다. 이 플랫폼에는 사용자 이미지 업로드 경로가 없어(관리자
# 공지용이 유일) 실제로는 콘텐츠 이미지가 전부 여기 해당한다.
IMAGES = "images"
# 본문이 AI 추출을 거쳤다. **"AI가 썼다"가 아니다** — 원문은 작가 것이고 AI가 한
# 일은 인물·씬·사건으로 나눈 것이다.
TEXT_AI_ASSISTED = "text_ai_assisted"


def empty() -> dict:
    return {IMAGES: False, TEXT_AI_ASSISTED: False}


def mark_images(db: Client, content_id: str) -> None:
    """이 콘텐츠에 AI 이미지가 들어갔다고 기록한다.

    **다른 축은 건드리지 않는다.** 표지를 새로 뽑았다고 텍스트 축이 꺼지면 그건
    표시를 지우는 것이다. 그래서 파이썬에서 먼저 합친 뒤 통째로 쓴다 — Firestore의
    `.update({FIELD: {...}})`는 그 필드 **전체를 갈아 끼우기** 때문이다(중첩 맵
    부분 병합이 아니다). 점 표기(`ai_provenance.images`)를 쓰지 않는 이유는 테스트
    더블의 얕은 update와 실물의 동작이 갈려서, 검사는 통과하는데 운영에서 다르게
    도는 상태가 되기 때문이다.
    """
    ref = db.collection(PUBLIC).document(content_id)
    doc = ref.get()
    if not doc.exists:
        return
    current = (doc.to_dict() or {}).get(FIELD) or {}
    if current.get(IMAGES):
        return          # 이미 켜져 있으면 쓸 것이 없다 (이미지 생성마다 쓰기 방지)
    ref.update({FIELD: {**empty(), **current, IMAGES: True}})

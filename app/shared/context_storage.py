"""발행물 본문(context) 읽기 — GCS.

콘텐츠의 본문은 Firestore 문서가 아니라 GCS에 있고(`context_storage_url`), 씬은 그
한 덩어리에 대한 offset/size로만 표시된다. 그래서 본문이 필요한 쪽은 전부 이 함수를
지난다 — 게임 진행(content), 이관(studio), 발행 전 diff(studio).

**여기 하나만 둔다.** 도메인마다 제 것을 두면 gs:// 파싱과 실패 처리가 갈리고, 갈린
쪽은 조용히 빈 본문을 돌려준다 — 그러면 씬이 빈 채로 이관되거나 diff가 "안 바뀜"이라고
답한다. studio가 content의 함수를 직접 import할 수 없으므로(도메인 경계) 공용 자리가
여기다.
"""
import logging

logger = logging.getLogger(__name__)


def download_context(url: str) -> str:
    """GCS에서 본문을 읽는다. 못 읽으면 빈 문자열이다.

    실패를 예외로 올리지 않는 것은 부르는 쪽 사정이 제각각이기 때문이다 — 게임은
    본문 없이도 진행 화면을 띄워야 하고, 이관은 빈 씬으로라도 그래프를 만들어야
    작가가 무엇이 비었는지 본다. 대신 로그에는 남는다.
    """
    if not url.startswith("gs://"):
        return ""
    bucket_name, _, blob_path = url[5:].partition("/")
    if not blob_path:
        return ""
    try:
        from google.cloud import storage
        return storage.Client().bucket(bucket_name).blob(blob_path).download_as_text(
            encoding="utf-8")
    except Exception as e:  # 네트워크·권한
        logger.warning(f"GCS context download failed ({url}): {e}")
        return ""

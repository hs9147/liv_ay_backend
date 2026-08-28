"""바이트를 버킷에 올리고 다운로드 URL을 돌려준다.

**media가 아니다.** 여기에는 AI도, 이미지 처리도 없다 — 바이트와 경로를 받아
`blob.upload_from_string`을 부르는 것이 전부다. 그런데 `ImageGenService`의 private
메서드로 있는 바람에, 그림을 저장하고 싶은 쪽은 전부 media 서비스를 통째로
들고 와서 밑줄 붙은 메서드를 건너와 불러야 했다(studio 에셋, 영상 키프레임).

파이어베이스 다운로드 토큰을 metadata에 심어 URL을 만든다 — 버킷을 공개로 열지
않고도 앱이 그 URL로 바로 받아 갈 수 있다.

(`bgm_gen_service`에도 같은 이름의 메서드가 따로 있다. 건드리지 않았다.)
"""
import json
import logging
import urllib.parse
import uuid
from typing import Optional

from google.cloud import storage

from app.core.config import get_settings

logger = logging.getLogger(__name__)


async def upload_bytes(
    data: bytes,
    content_type: str = "image/webp",
    path: Optional[str] = None,
) -> str:
    if path is None:
        path = f"image/{uuid.uuid4().hex}"

    # `"webp"`처럼 형식 이름만 넘기던 자리가 둘 있었다. 그러면 blob에
    # `Content-Type: webp`가 박히는데, 이건 MIME 타입이 아니다 — 브라우저는 그 응답을
    # 그림으로 못 읽는다. 앱은 바이트를 직접 디코드해서 멀쩡했고 **웹에서만 조용히
    # 깨졌다.** 던져서 다시는 조용히 지나가지 않게 한다.
    if "/" not in content_type:
        raise ValueError(f"content_type은 MIME 타입이어야 한다: {content_type!r}")

    try:
        bucket = storage.Client().bucket(get_settings().gcs_bucket_name)
        blob = bucket.blob(path)

        token = str(uuid.uuid4())
        gs_url = (
            f"https://firebasestorage.googleapis.com/v0/b/"
            f"{bucket.name}/o/"
            f"{urllib.parse.quote(path, safe='')}"
            f"?alt=media&token={token}"
        )

        blob.metadata = {"firebaseStorageDownloadTokens": token}
        blob.upload_from_string(data, content_type=content_type)

        return gs_url
    except Exception as e:
        logger.error(f"GCS upload failed: {e}")
        raise


def delete_by_url(url: str) -> bool:
    """`upload_bytes`가 돌려준 URL이 가리키는 객체를 지운다.

    **던지지 않는다.** 부르는 쪽은 노드를 지우는 중이고, 그 요청이 실패하면 작가는
    "지워지지 않았다"고 듣는데 문서는 이미 없다. 못 지운 객체는 요금이지만 그건
    로그로 남기면 되고, 되돌릴 수 없는 쪽은 반대편이다.

    URL 모양을 모르면 아무것도 안 한다 — 다른 무언가를 지우는 것보다 남기는 편이 낫다.
    """
    marker = "/o/"
    if not url.startswith("https://firebasestorage.googleapis.com/") or marker not in url:
        logger.warning(f"GCS delete skipped, unrecognized url: {url}")
        return False
    path = urllib.parse.unquote(url.split(marker, 1)[1].split("?", 1)[0])
    try:
        storage.Client().bucket(get_settings().gcs_bucket_name).blob(path).delete()
        return True
    except Exception as e:
        logger.warning(f"GCS delete failed for {path}: {e}")
        return False


def delete_prefix(prefix: str) -> int:
    """그 접두사 아래를 전부 지우고 지운 개수를 돌려준다.

    한 사람의 것을 통째로 지울 때 문서를 읽어 URL을 하나씩 파싱할 이유가 없다 —
    경로가 이미 uid로 시작한다. 객체 수만큼 돌지만 노드 수만큼 읽지는 않는다.

    **접두사가 비면 아무것도 안 한다.** 빈 문자열은 버킷 전체를 뜻한다.
    """
    if not prefix:
        raise ValueError("prefix must not be empty")
    client = storage.Client()
    bucket = client.bucket(get_settings().gcs_bucket_name)
    removed = 0
    for blob in client.list_blobs(bucket, prefix=prefix):
        blob.delete()
        removed += 1
    return removed


def upload_json(payload: dict, path: str) -> None:
    """JSON 한 덩이를 그 자리에 쓴다. 다운로드 토큰은 심지 않는다 — 이건 앱이 받아
    가는 그림이 아니라 서버만 읽는 이관본이다."""
    blob = storage.Client().bucket(get_settings().gcs_bucket_name).blob(path)
    blob.upload_from_string(
        json.dumps(payload, ensure_ascii=False, default=str), content_type="application/json")


def download_json(path: str) -> Optional[dict]:
    """그 자리의 JSON. 없으면 None — 없는 것과 못 읽는 것을 구분한다."""
    from google.cloud.exceptions import NotFound

    blob = storage.Client().bucket(get_settings().gcs_bucket_name).blob(path)
    try:
        return json.loads(blob.download_as_text())
    except NotFound:
        return None


def set_prefix_storage_class(prefix: str, storage_class: str) -> int:
    """그 접두사 아래의 스토리지 클래스를 바꾸고 바뀐 개수를 돌려준다.

    아카이브 단계는 파일을 지우지 않는다 — 재구독하면 돌려줘야 하므로 **싸게 재워
    둘 뿐이다**(A-2 ②). 되살릴 때 같은 함수로 되돌린다.
    """
    if not prefix:
        raise ValueError("prefix must not be empty")
    client = storage.Client()
    bucket = client.bucket(get_settings().gcs_bucket_name)
    changed = 0
    for blob in client.list_blobs(bucket, prefix=prefix):
        if blob.storage_class == storage_class:
            continue
        blob.update_storage_class(storage_class)
        changed += 1
    return changed

"""클라이언트가 구운 산출물을 올릴 자리를 내준다 (universe 업로드 스키마 v1 §2).

D-f 해소(총괄 2026-08)로 **컴퓨팅은 클라이언트에서** 한다. 브라우저가 웹툰 페이지를
그려 올리고, 서버는 받은 것을 검증한다(C7).

**바이트는 이 서비스를 지나지 않는다.** 서명한 PUT URL만 내주고 클라이언트가 GCS로
직접 올린다. media-api가 그 반대의 대가를 이미 치렀다 — 인코딩 한 건이 211MB인데
512Mi·동시 80인 인스턴스에 얹으니 두 건만 겹쳐도 그 인스턴스의 결제 요청까지 함께
죽어서, 2Gi 전용 서비스를 따로 세워야 했다. 60초 쇼츠를 studio-api로 통과시키면 같은
일이 여기서 반복된다.

**제약은 서명에 박는다.** 경로·Content-Type·크기 범위를 서명이 품고 있어서, 어긋난
업로드는 검증 이전에 GCS가 거절한다. 클라이언트가 경로를 고르게 두면 남의 자리에
쓸 수 있으므로 경로는 서버가 정한다.
"""
import logging
import uuid
from datetime import timedelta

from google.auth import default as google_auth_default
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.cloud import storage

from app.core.config import get_settings
from app.core.errors import AppError

logger = logging.getLogger(__name__)

_credentials = None


def _signing_identity() -> tuple[str, str]:
    """서명할 신원 — 이메일과 접근 토큰.

    Cloud Run의 ADC는 **토큰만** 들고 있어 스스로 서명하지 못한다
    (`you need a private key to sign credentials`). 대신 이 둘을 넘기면
    라이브러리가 IAM SignBlob API에 서명을 맡긴다 — 그래서 서비스 계정에
    자기 자신에 대한 `roles/iam.serviceAccountTokenCreator`가 필요하고,
    그것이 없으면 여기가 아니라 IAM에서 막힌다.

    키 파일을 발급하지 않으려고 이 길을 쓴다(ADC 원칙).
    """
    global _credentials
    if _credentials is None:
        _credentials, _ = google_auth_default()
    if not _credentials.valid:
        _credentials.refresh(GoogleAuthRequest())
    return _credentials.service_account_email, _credentials.token

# 업로드 스키마 v1 §4 — 웹툰
PAGE_MAX_BYTES = 4 * 1024 * 1024
PAGES_MAX = 200
TOTAL_MAX_BYTES = 120 * 1024 * 1024
PAGE_CONTENT_TYPE = "image/webp"

# 한 번의 발행 동작에 필요한 만큼. 길면 유출된 URL의 수명이 길어진다.
URL_TTL = timedelta(minutes=15)


def _bucket():
    return storage.Client().bucket(get_settings().gcs_bucket_name)


class StudioUploadGrantService:
    def __init__(self, db, graph):
        self.db = db
        self.graph = graph

    def grant_comic_pages(self, uid: str, work_node_id: str, sizes: list[int]) -> dict:
        """웹툰 페이지 업로드 자리. 장수와 장별 크기를 받아 자리마다 서명 URL을 준다.

        크기를 미리 받는 이유는 서명에 `x-goog-content-length-range`를 넣기 위해서다 —
        올린 뒤에 크다고 돌려보내는 것보다 아예 못 올리게 하는 쪽이 낫다.

        `session`으로 자리를 나눈다. 재발행이 같은 경로를 덮으면, 발행이 중간에
        실패했을 때 이미 나가 있던 웹툰이 반쯤 갈린 상태로 남는다.
        """
        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")

        if not sizes or len(sizes) > PAGES_MAX:
            raise AppError("UNIVERSE_UPLOAD_COUNT", max_pages=PAGES_MAX, given=len(sizes))
        if any(s <= 0 or s > PAGE_MAX_BYTES for s in sizes):
            raise AppError("UNIVERSE_UPLOAD_TOO_LARGE", max_bytes=PAGE_MAX_BYTES)
        if sum(sizes) > TOTAL_MAX_BYTES:
            raise AppError("UNIVERSE_UPLOAD_TOO_LARGE", max_bytes=TOTAL_MAX_BYTES,
                           given=sum(sizes))

        session = uuid.uuid4().hex[:12]
        bucket = _bucket()
        signer_email, signer_token = _signing_identity()
        items = []
        for page_no, size in enumerate(sizes, start=1):
            path = f"comics/{uid}/{work_node_id}/{session}/p{page_no}.webp"
            url = bucket.blob(path).generate_signed_url(
                version="v4",
                expiration=URL_TTL,
                method="PUT",
                content_type=PAGE_CONTENT_TYPE,
                # 서명한 크기 그대로만 받는다 — 범위가 아니라 한 점이다.
                headers={"x-goog-content-length-range": f"{size},{size}"},
                service_account_email=signer_email,
                access_token=signer_token,
            )
            items.append({"page_no": page_no, "path": path, "url": url, "bytes": size})

        logger.info(
            f"comic upload granted: {len(items)} pages for work {work_node_id} by {uid}",
            extra={"op": "upload.grant", "uid": uid, "pages": len(items)},
        )
        return {
            "session": session,
            "content_type": PAGE_CONTENT_TYPE,
            "expires_in_seconds": int(URL_TTL.total_seconds()),
            "items": items,
        }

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

서버가 고르는 그 경로가 `contents/` 아래인 이유는 `PUBLISH_ROOT`에 적어 두었다.
"""
import logging
import urllib.parse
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
PAGE_MIN_WIDTH = 690
PAGE_MAX_WIDTH = 1600
# WebP 머리에서 폭을 읽는 데 필요한 만큼. 파일을 통째로 받지 않는다.
HEADER_BYTES = 32

# 업로드 스키마 v1 §4 — 영상
VIDEO_MAX_BYTES = 200 * 1024 * 1024
# mp4만 고집하면 브라우저가 못 구운다 — MediaRecorder가 내는 것은 대개 webm이다.
# 컴퓨팅을 클라이언트에 둔 이상 클라이언트가 만들 수 있는 것을 받는다(스키마 §4).
VIDEO_CONTENT_TYPES = ("video/mp4", "video/webm")

# 한 번의 발행 동작에 필요한 만큼. 길면 유출된 URL의 수명이 길어진다.
URL_TTL = timedelta(minutes=15)


# 올라간 바이트가 사는 자리. **studio 네임스페이스가 아니다.**
#
# A-2 수명주기(요구사항 §수명주기)는 Studio 데이터를 아카이브하고 1년 뒤 지운다.
# 그런데 웹툰·쇼츠는 VN과 달리 발행 시 복사본을 만들지 않고 **올라온 객체를 그대로**
# 콘텐츠 문서가 가리킨다. 그것이 `comics/`·`reels/`에 있으면 그 규칙이 켜지는 날
# **서비스 중인 웹툰이 함께 지워진다** — "발행물은 수명주기 대상이 아니다"라는 그
# 문서의 못박음과 정면으로 어긋난다. 발행 문서의 `studio_assets/` 검사도 이건 못 잡는다.
#
# VN은 발행 때 에셋을 여기로 복사해서(`node_publish_service._copy_asset`) 같은 선을
# 지킨다. 여기서는 **처음부터 이 자리로 올린다** — 서명 경로는 어차피 서버가 정하므로
# 복사할 이유가 없다. 200장을 복사하면 발행 한 번에 GCS 왕복이 그만큼 더 붙는다.
#
# 발행까지 못 간 자리가 이 아래 남는 것은 예전과 같다 — 다음 발행의 sweep이 쓸어 간다.
PUBLISH_ROOT = "contents"


def _publish_prefix(uid: str, work_node_id: str, kind: str) -> str:
    """이 작가·이 작품·이 종류의 자리. **종류를 섞지 않는다** — 한 작품이 웹툰과
    쇼츠를 함께 내면, 섞인 자리에서는 한쪽 발행의 sweep이 다른 쪽 발행물을 지운다.
    """
    return f"{PUBLISH_ROOT}/{uid}/{work_node_id}/{kind}/"


def _bucket():
    return storage.Client().bucket(get_settings().gcs_bucket_name)


def webp_width(header: bytes) -> int | None:
    """WebP 머리에서 폭을 읽는다. 못 읽으면 None — 추측하지 않는다.

    세 가지 꼴이 있다(VP8·VP8L·VP8X). 우리 렌더러가 내는 것은 한 가지지만, 여기는
    **클라이언트가 보낸 것을 믿지 않는 자리**라 남이 만든 파일도 읽을 수 있어야 한다.
    """
    if len(header) < 30 or header[0:4] != b"RIFF" or header[8:12] != b"WEBP":
        return None
    chunk = header[12:16]
    if chunk == b"VP8X":
        return int.from_bytes(header[24:27], "little") + 1
    if chunk == b"VP8 ":
        return int.from_bytes(header[26:28], "little") & 0x3FFF
    if chunk == b"VP8L":
        bits = int.from_bytes(header[21:25], "little")
        return (bits & 0x3FFF) + 1
    return None


def container_matches(content_type: str, header: bytes) -> bool:
    """머리 바이트가 그 타입과 맞는가. 이름만 믿지 않는다.

    Content-Type은 올리는 쪽이 정하는 값이라, 그것만 보면 zip에 `video/mp4`를 붙여
    올릴 수 있다. 디코딩까지는 안 한다(그건 바이트를 받는다는 뜻이고 이 설계가 피한
    비용이다) — 컨테이너가 그 컨테이너인지까지만 본다.
    """
    if content_type == "video/mp4":
        return len(header) >= 12 and header[4:8] == b"ftyp"
    if content_type == "video/webm":
        return header[:4] == b"\x1a\x45\xdf\xa3"   # EBML
    return False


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
            path = f"{_publish_prefix(uid, work_node_id, 'comics')}{session}/p{page_no}.webp"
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

    def verify_comic_pages(self, uid: str, work_node_id: str, session: str,
                           page_count: int) -> list[dict]:
        """올라온 것을 확인한다 (C7). 통과한 것만 발행 문서에 들어간다.

        바이트를 받지 않았으므로 여기서 볼 수 있는 것은 객체 메타데이터와 **머리 몇
        바이트**뿐이다. 그것이 이 경계에서 가능한 최대치이고, 그래서 검증했다고
        말할 수 있는 것도 딱 그만큼이다.

        확인하면서 다운로드 토큰을 심는다 — 버킷을 공개로 열지 않고도 universe가
        그 URL로 받아 갈 수 있게 하는 기존 규약(`media_storage.upload_bytes`)과 같다.
        """
        if not 0 < page_count <= PAGES_MAX:
            raise AppError("UNIVERSE_UPLOAD_COUNT", max_pages=PAGES_MAX, given=page_count)

        bucket = _bucket()
        pages, total = [], 0
        for page_no in range(1, page_count + 1):
            path = f"{_publish_prefix(uid, work_node_id, 'comics')}{session}/p{page_no}.webp"
            blob = bucket.get_blob(path)
            if blob is None:
                raise AppError("UNIVERSE_UPLOAD_MISSING", path=path)
            if blob.content_type != PAGE_CONTENT_TYPE:
                raise AppError("UNIVERSE_UPLOAD_TYPE",
                               expected=PAGE_CONTENT_TYPE, given=blob.content_type)
            size = blob.size or 0
            if size <= 0 or size > PAGE_MAX_BYTES:
                raise AppError("UNIVERSE_UPLOAD_TOO_LARGE", max_bytes=PAGE_MAX_BYTES, given=size)
            total += size
            if total > TOTAL_MAX_BYTES:
                raise AppError("UNIVERSE_UPLOAD_TOO_LARGE",
                               max_bytes=TOTAL_MAX_BYTES, given=total)

            width = webp_width(blob.download_as_bytes(start=0, end=HEADER_BYTES - 1))
            if width is None or not PAGE_MIN_WIDTH <= width <= PAGE_MAX_WIDTH:
                raise AppError("UNIVERSE_UPLOAD_DIMENSION",
                               min_width=PAGE_MIN_WIDTH, max_width=PAGE_MAX_WIDTH, given=width)

            token = str(uuid.uuid4())
            blob.metadata = {"firebaseStorageDownloadTokens": token}
            blob.patch()
            pages.append({
                "page_no": page_no,
                "url": (f"https://firebasestorage.googleapis.com/v0/b/{bucket.name}/o/"
                        f"{urllib.parse.quote(path, safe='')}?alt=media&token={token}"),
                "width": width,
                "bytes": size,
            })

        logger.info(f"comic pages verified: {len(pages)} for work {work_node_id} by {uid}")
        return pages

    def grant_reel_video(self, uid: str, work_node_id: str, size: int,
                         content_type: str) -> dict:
        """영상 한 편을 올릴 자리. 웹툰과 같은 규칙이고 파일이 하나일 뿐이다."""
        work = self.graph.get_node(uid, work_node_id)
        if work.get("type") != "work":
            raise AppError("STUDIO_NODE_TYPE_MISMATCH", expected="work")
        if content_type not in VIDEO_CONTENT_TYPES:
            raise AppError("UNIVERSE_UPLOAD_TYPE",
                           expected=list(VIDEO_CONTENT_TYPES), given=content_type)
        if size <= 0 or size > VIDEO_MAX_BYTES:
            raise AppError("UNIVERSE_UPLOAD_TOO_LARGE", max_bytes=VIDEO_MAX_BYTES, given=size)

        session = uuid.uuid4().hex[:12]
        ext = "mp4" if content_type == "video/mp4" else "webm"
        path = f"{_publish_prefix(uid, work_node_id, 'reels')}{session}/v.{ext}"
        signer_email, signer_token = _signing_identity()
        url = _bucket().blob(path).generate_signed_url(
            version="v4", expiration=URL_TTL, method="PUT",
            content_type=content_type,
            headers={"x-goog-content-length-range": f"{size},{size}"},
            service_account_email=signer_email, access_token=signer_token,
        )
        logger.info(f"reel upload granted: {ext} {size}B for work {work_node_id} by {uid}")
        return {"session": session, "content_type": content_type,
                "expires_in_seconds": int(URL_TTL.total_seconds()),
                "item": {"path": path, "url": url, "bytes": size}}

    def verify_reel_video(self, uid: str, work_node_id: str, session: str,
                          content_type: str) -> dict:
        """올라온 영상을 확인한다 (C7).

        길이·해상도는 보지 않는다 — 확실히 알려면 디코딩해야 하고, 그것은 서버가
        바이트를 읽는다는 뜻이라 이 설계가 피한 비용이다. 그래서 그 둘은 **작가가
        신고한 값**으로 저장하고 화면에서도 그렇게 말한다(스키마 §4).
        """
        if content_type not in VIDEO_CONTENT_TYPES:
            raise AppError("UNIVERSE_UPLOAD_TYPE",
                           expected=list(VIDEO_CONTENT_TYPES), given=content_type)
        ext = "mp4" if content_type == "video/mp4" else "webm"
        path = f"{_publish_prefix(uid, work_node_id, 'reels')}{session}/v.{ext}"

        bucket = _bucket()
        blob = bucket.get_blob(path)
        if blob is None:
            raise AppError("UNIVERSE_UPLOAD_MISSING", path=path)
        if blob.content_type != content_type:
            raise AppError("UNIVERSE_UPLOAD_TYPE",
                           expected=content_type, given=blob.content_type)
        size = blob.size or 0
        if size <= 0 or size > VIDEO_MAX_BYTES:
            raise AppError("UNIVERSE_UPLOAD_TOO_LARGE", max_bytes=VIDEO_MAX_BYTES, given=size)
        if not container_matches(content_type, blob.download_as_bytes(start=0, end=HEADER_BYTES - 1)):
            # 이름만 맞고 속이 다른 파일 — 타입은 올리는 쪽이 정하는 값이라 믿지 않는다.
            raise AppError("UNIVERSE_UPLOAD_TYPE", expected=content_type, given="mismatched")

        token = str(uuid.uuid4())
        blob.metadata = {"firebaseStorageDownloadTokens": token}
        blob.patch()
        logger.info(f"reel verified: {ext} {size}B for work {work_node_id} by {uid}")
        return {
            "url": (f"https://firebasestorage.googleapis.com/v0/b/{bucket.name}/o/"
                    f"{urllib.parse.quote(path, safe='')}?alt=media&token={token}"),
            "content_type": content_type,
            "bytes": size,
        }

    def sweep_other_sessions(self, uid: str, kind: str, work_node_id: str,
                             keep_session: str) -> int:
        """방금 낸 것만 남기고 이 작품의 나머지 업로드를 지운다 (스키마 U-1·U-3).

        두 가지가 한꺼번에 정리된다:

        - **옛 회차**: 재발행하면 이전 회차 파일은 아무도 안 본다. 발행 문서가 이미 새
          URL을 가리키고 있어서, 남겨 둬도 되돌릴 길이 되어 주지 않는다 — 그냥 요금이다.
        - **버리고 간 시도**: 굽고 올리다 그만둔 자리. 서버는 작가가 그만둔 것을 알 수
          없으므로 그 순간에는 못 지우고, **다음 발행 때** 함께 쓸려 나간다.

        그래서 마지막으로 발행한 뒤 버려진 자리는 남는다. 그건 알고 남기는 것이다 —
        지우려면 "이 작가가 다시는 안 낼 것"을 알아야 하는데 그건 알 수 없다.

        **발행을 실패시키지 않는다.** 청소가 안 됐다고 이미 성공한 발행을 되돌리면,
        작가는 낸 것이 안 났다고 듣는다. 못 지운 것은 로그로 남긴다.
        """
        prefix = _publish_prefix(uid, work_node_id, kind)
        keep = f"{prefix}{keep_session}/"
        removed = 0
        try:
            client = storage.Client()
            for blob in client.list_blobs(_bucket(), prefix=prefix):
                if blob.name.startswith(keep):
                    continue
                blob.delete()
                removed += 1
        except Exception as e:
            logger.warning(
                f"upload sweep failed for {prefix}: {e}",
                extra={"op": "upload.sweep", "uid": uid, "work": work_node_id})
            return removed
        if removed:
            logger.info(f"upload sweep: {removed} object(s) under {prefix} by {uid}")
        return removed

"""발행물 본문 읽기 — 이 함수가 조용히 빈 문자열을 돌려주는 자리들.

빈 문자열은 여기서 정상적인 답이다(부르는 쪽이 본문 없이도 진행해야 한다). 그래서
**어떤 입력이 빈 문자열이 되는지가 규칙**이고, 그게 흐트러지면 씬이 빈 채로 이관되거나
발행 전 diff가 "안 바뀜"이라고 답한다 — 둘 다 오류 없이 일어난다.
"""
from unittest.mock import patch

from app.shared.context_storage import download_context


def test_only_gs_urls_are_read():
    """https URL이나 빈 값을 GCS 경로로 오해하면 버킷 이름이 엉뚱하게 잘린다.

    빈 문자열이 나오는 것만으로는 부족하다 — 잘못 자른 경로로 GCS를 부르고 실패해서
    빈 문자열이 나와도 검사가 통과해 버린다. **아예 부르지 않는지**를 본다.
    """
    with patch("google.cloud.storage.Client") as client:
        assert download_context("") == ""
        assert download_context("https://storage.googleapis.com/bucket/ctx.txt") == ""
        assert download_context("gs://bucket") == ""      # 경로 없음

    client.assert_not_called()


def test_a_gs_url_is_split_into_bucket_and_path():
    with patch("google.cloud.storage.Client") as client:
        blob = client.return_value.bucket.return_value.blob
        blob.return_value.download_as_text.return_value = "본문"

        assert download_context("gs://my-bucket/contents/uid/ctx.txt") == "본문"

    client.return_value.bucket.assert_called_once_with("my-bucket")
    blob.assert_called_once_with("contents/uid/ctx.txt")


def test_a_failed_read_is_an_empty_string_not_an_exception():
    # 게임 진행·이관 어느 쪽도 본문을 못 읽었다고 멈추지 않는다. 대신 로그에 남는다.
    with patch("google.cloud.storage.Client", side_effect=RuntimeError("권한 없음")):
        assert download_context("gs://bucket/ctx.txt") == ""

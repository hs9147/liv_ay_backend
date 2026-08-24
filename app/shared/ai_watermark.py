"""산출물 파일 자체에 붙는 생성형 AI 표시 (총괄 확정 2026-08 — 권고안 2번).

앱은 AI 이미지·영상을 **기기 갤러리로 저장**한다(`Gal.putImage/putVideo`). 파티 공유도
있다. 표시 의무가 가장 강하게 걸리는 것이 배포 가능한 산출물인데, 지금까지 원본
바이트가 아무 표식 없이 나갔다 — 오히려 negative prompt가 워터마크를 지우도록
지시한다(`app/models/image.py`).

**메타데이터를 택했고, 가시 워터마크는 택하지 않았다.** 워터마크는 확실하지만
작가가 굿즈 인쇄(300DPI)·홍보에 쓸 그림을 훼손한다 — 같은 그림이 두 용도로 쓰이는
구조라 정면으로 부딪힌다. 메타데이터는 비파괴적이고, 나중에 워터마크를 얹는 선택을
막지도 않는다. 다만 **편집·재인코딩·스크린샷으로 날아간다** — 그 한계를 알고 쓰는
것이고, 지우는 데 의도가 필요하다는 점이 표시의 의미다.

값은 IPTC `digitalSourceType`의 `trainedAlgorithmicMedia`를 쓴다. 자체 문자열을
지어내면 어느 도구도 읽지 못한다 — 표준값이라야 갤러리·편집기·검증 도구가 안다.
"""
import logging

logger = logging.getLogger(__name__)

# IPTC NewsCodes — "생성형 AI가 만든 것". C2PA·Adobe·Google이 같은 값을 읽는다.
TRAINED_ALGORITHMIC_MEDIA = (
    "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia")

XMP_PACKET = (
    '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>'
    '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    '<rdf:Description rdf:about=""'
    ' xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/">'
    f'<Iptc4xmpExt:DigitalSourceType>{TRAINED_ALGORITHMIC_MEDIA}'
    '</Iptc4xmpExt:DigitalSourceType>'
    '</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>'
).encode("utf-8")

# 영상 컨테이너에는 XMP 대신 태그를 쓴다. mp4 표준 키가 아니라 ffmpeg가 쓰는 이름이라
# 재생기마다 읽는 정도가 다르지만, 같은 표준값을 담는다.
VIDEO_METADATA = {"digital_source_type": TRAINED_ALGORITHMIC_MEDIA}


def ffmpeg_metadata_args() -> list[str]:
    """ffmpeg에 붙일 인자. 재인코딩 없이 컨테이너 태그만 바꾼다.

    **`-movflags use_metadata_tags`가 반드시 함께 간다.** mp4 muxer는 자기가 아는
    표준 키만 쓰고 나머지는 **조용히 버린다** — 이 플래그가 없으면 `-metadata`를
    넘겨도 파일에 아무것도 안 남고, ffmpeg는 성공으로 끝난다. 2026-08에 실제 파일을
    열어 보고 찾았다(그 전 검사는 인자 목록만 봐서 통과하고 있었다).

    출력이 mp4일 때만 유효한 플래그다. 다른 컨테이너로 쓰려면 여기부터 다시 본다.
    """
    args = ["-movflags", "use_metadata_tags"]
    for key, value in VIDEO_METADATA.items():
        args += ["-metadata", f"{key}={value}"]
    return args

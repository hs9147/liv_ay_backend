"""배포 단위가 **실제로** 무엇을 끌어오는지.

Dockerfile에서 `requirements/media.txt` 한 줄을 지우는 것은 쉽다. 어려운 것은 그
이미지가 정말 그것 없이 뜨는지다 — import 하나가 남아 있으면 **부팅에서 죽고**,
그때는 이미 배포된 뒤다.

여기서는 각 entrypoint를 **새 프로세스에서** import해서 `sys.modules`를 본다.
같은 프로세스에서 보면 다른 검사가 먼저 불러 둔 것까지 세어져 아무것도 못 잡는다.

`google-genai`는 여기 목록에 없다. 이건 미디어가 아니라 장면 생성·모더레이션이
쓰는 것이고, media를 떼면서 같이 떨어지면 app-api가 **부팅은 되고 첫 장면에서**
죽는다 — 실제로 media.txt 안에 들어 있었다(requirements/ai.txt로 분리).
"""
import json
import subprocess
import sys

import pytest

# media.txt에만 있는 것들. 이 중 하나라도 딸려 오면 그 단위는 media.txt를 못 던다.
MEDIA_ONLY = ["replicate", "imageio_ffmpeg", "soundfile", "google.cloud.texttospeech"]

PROBE = """
import os, sys, json
os.environ.setdefault("GCP_PROJECT_ID", "t")
os.environ.setdefault("GCS_BUCKET_NAME", "t")
import app.entrypoints.{unit}  # noqa
loaded = set(sys.modules)
print(json.dumps({{
    "media_pkgs": sorted(p for p in {media!r} if any(
        m == p or m.startswith(p + ".") for m in loaded)),
    "media_services": sorted(m for m in loaded
                             if m.startswith("app.domains.media.services")),
}}))
"""


def _probe(unit: str) -> dict:
    res = subprocess.run(
        [sys.executable, "-c", PROBE.format(unit=unit, media=MEDIA_ONLY)],
        capture_output=True, text=True, cwd=".",
    )
    assert res.returncode == 0, f"{unit} import 실패:\n{res.stderr[-2000:]}"
    return json.loads(res.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("unit", ["app_api", "universe_api", "world_api"])
def test_media_없이_뜬다(unit):
    """이 셋은 Dockerfile에서 media.txt를 안 깐다. 하나라도 끌어오면 부팅이 깨진다."""
    found = _probe(unit)

    assert not found["media_pkgs"], (
        f"{unit}이 media 전용 패키지를 끌어온다: {found['media_pkgs']}")
    assert not found["media_services"], (
        f"{unit}이 media 서비스를 모듈 수준에서 import한다: {found['media_services']}")


def test_media_api는_당연히_끌어온다():
    """반대 방향 — 여기서 안 끌어오면 라우트가 안 붙은 것이다."""
    found = _probe("media_api")

    assert found["media_services"]

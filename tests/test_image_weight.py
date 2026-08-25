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
import pathlib
import re
import subprocess
import sys

import pytest

# media.txt(그림·영상)에만 있는 것들. 이 중 하나라도 딸려 오면 그 단위는 못 던다.
# `Pillow`는 여기 없다 — reportlab(PDF, base)이 끌고 오므로 media와 무관하다.
MEDIA_ONLY = ["replicate", "imageio_ffmpeg"]

# audio.txt에만 있는 것들.
AUDIO_ONLY = ["soundfile", "google.cloud.texttospeech"]

PROBE = """
import os, sys, json
os.environ.setdefault("GCP_PROJECT_ID", "t")
os.environ.setdefault("GCS_BUCKET_NAME", "t")
import app.entrypoints.{unit}  # noqa
loaded = set(sys.modules)
print(json.dumps({{
    "pkgs": sorted(p for p in {pkgs!r} if any(
        m == p or m.startswith(p + ".") for m in loaded)),
    "media_services": sorted(m for m in loaded
                             if m.startswith("app.domains.media.services")),
}}))
"""


def _probe(unit: str, pkgs: list[str] = MEDIA_ONLY + AUDIO_ONLY) -> dict:
    res = subprocess.run(
        [sys.executable, "-c", PROBE.format(unit=unit, pkgs=pkgs)],
        capture_output=True, text=True, cwd=".",
    )
    assert res.returncode == 0, f"{unit} import 실패:\n{res.stderr[-2000:]}"
    return json.loads(res.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("unit", ["app_api", "universe_api", "world_api"])
def test_그림도_소리도_없이_뜬다(unit):
    """이 셋은 media.txt도 audio.txt도 안 깐다. 하나라도 끌어오면 부팅이 깨진다."""
    found = _probe(unit)

    assert not found["pkgs"], (
        f"{unit}이 없는 패키지를 끌어온다: {found['pkgs']}")
    assert not found["media_services"], (
        f"{unit}이 media 서비스를 모듈 수준에서 import한다: {found['media_services']}")


def test_studio는_그림_영상_없이_뜬다():
    """studio-api는 audio.txt까지만 깐다 — 에셋 생성은 media-api에 위임한다.

    소리(audio) 쪽은 여기서 못 본다: `audio.router`가 TTS·BGM 서비스를 **호출 시점에**
    import해서 부팅에는 안 걸린다. 그건 아래 Dockerfile 검사가 대신 잡는다.
    """
    found = _probe("studio_api", MEDIA_ONLY)

    assert not found["pkgs"], (
        f"studio-api가 그림·영상 패키지를 끌어온다: {found['pkgs']}")


def test_media_api는_당연히_끌어온다():
    """반대 방향 — 여기서 안 끌어오면 라우트가 안 붙은 것이다."""
    found = _probe("media_api")

    assert found["media_services"]


# ── 지연 import는 부팅으로 안 잡힌다. 그건 Dockerfile로 고정한다 ──────

ROOT = pathlib.Path(__file__).resolve().parents[1]

# 배포 단위 → 그 이미지가 깔아야 하는 requirements 파일
EXPECTED = {
    "Dockerfile": {"base", "ai"},                              # app-api
    "Dockerfile.studio": {"base", "ai", "audio"},              # audio.router (TTS)
    "Dockerfile.media": {"base", "ai", "audio", "media"},
    "Dockerfile.universe": {"base"},
    # world는 base만 깔던 이미지였다. scenes 라우트가 world_api에 붙으면서
    # vertex_ai_service를 타게 됐고, 그건 `from google import genai`다(ai.txt).
    # 빼면 이미지는 빌드되지만 컨테이너가 ImportError로 못 뜬다 — 2026-08 world-api
    # 배포가 실제로 그것으로 막혔다.
    "Dockerfile.world": {"base", "ai"},
}


@pytest.mark.parametrize("dockerfile,expected", sorted(EXPECTED.items()))
def test_이미지가_깔아야_할_것을_깐다(dockerfile, expected):
    """`audio.router`는 TTS 서비스를 호출 시점에 import한다 — **부팅은 되고 그
    엔드포인트를 부를 때 죽는다.** import 그래프로는 안 잡히는 종류라, 어느 이미지가
    무엇을 까는지를 여기서 고정한다.
    """
    text = (ROOT / dockerfile).read_text(encoding="utf-8")
    installed = set(re.findall(r"-r requirements/([a-z]+)\.txt", text))

    assert installed == expected, (
        f"{dockerfile}이 까는 것: {sorted(installed)} / 기대: {sorted(expected)}")


def test_합본은_전부를_덮는다():
    """로컬은 requirements.txt 하나로 다 깐다 — 빠지면 로컬에서만 안 되는 것이 생긴다."""
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    listed = set(re.findall(r"-r requirements/([a-z]+)\.txt", text))

    assert listed == set().union(*EXPECTED.values())


def test_아무도_aiplatform을_쓰지_않는다():
    """media.txt에서 뺐다(2026-08). 가장 무거운 항목이었고, 부르는 자리가 없었다.

    Vertex는 `google-genai`를 `vertexai=True`로 쓴다 — genai는 aiplatform을
    의존하지 않는다(패키지 메타데이터 확인). 다시 import하는 자리가 생기면
    **부팅은 되고 그 자리에서** 죽으므로 여기서 막는다.
    """
    offenders = []
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"^\s*(?:from|import)\s+(vertexai|google\.cloud\.aiplatform)",
                             text, re.MULTILINE):
            offenders.append(f"{path.relative_to(ROOT)}: {m.group(1)}")

    assert not offenders, (
        f"aiplatform을 import하는 자리가 생겼다 — requirements/media.txt에 다시 "
        f"넣거나 genai로 바꿔야 한다: {offenders}")

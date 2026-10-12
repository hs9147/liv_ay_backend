"""분리 배포 단위는 이미지와 배포 스크립트를 갖는다.

`test_entrypoint_surfaces.py`는 **무엇이 어디에 붙어 있는가**를 본다. 여기서는 그 단위를
**실제로 띄울 수 있는가**를 본다 — entrypoint만 늘고 `Dockerfile.*`이나 `deploy-*.sh`가
없으면 코드는 통과하는데 배포할 방법이 없다. world-api가 실제로 그 상태였다.

app-api는 이 규약 밖이다: 이미지가 `Dockerfile`이고 `app.main:app`(호환 셔틀)을 띄우며
배포는 `deploy.sh` 하나다. 최초 배포가 프로젝트·SA·시크릿을 만드는 쪽이라
모양이 다르고, 그 차이는 여기서 검사 대상이 아니다.
"""
import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]

# 분리 배포 단위: entrypoint 모듈 ↔ 이미지 ↔ 배포 스크립트
SPLIT_UNITS = ["studio", "universe", "world", "media"]


def _entrypoints() -> set[str]:
    return {p.stem.removesuffix("_api") for p in (ROOT / "app" / "entrypoints").glob("*_api.py")}


def test_every_split_entrypoint_has_an_image_and_a_deploy_script():
    for unit in _entrypoints() - {"app"}:
        assert unit in SPLIT_UNITS, f"{unit}: 배포 단위가 늘었는데 이 테스트가 모른다"
        assert (ROOT / f"Dockerfile.{unit}").exists(), unit
        script = ROOT / f"deploy-{unit}.sh"
        assert script.exists(), unit
        assert script.stat().st_mode & 0o111, f"deploy-{unit}.sh 실행 권한 없음"


def test_each_image_launches_its_own_entrypoint():
    # 복사해 만드는 파일들이라 CMD가 남의 것을 띄우는 실수가 실제로 가능하다.
    # 그러면 두 서비스가 같은 앱을 돌리고, 라우트 표면 테스트는 그것을 보지 못한다.
    for unit in SPLIT_UNITS:
        text = (ROOT / f"Dockerfile.{unit}").read_text(encoding="utf-8")
        assert f"app.entrypoints.{unit}_api:app" in text, unit


def test_each_deploy_script_builds_its_own_image_and_service():
    services = {}
    for unit in SPLIT_UNITS:
        text = (ROOT / f"deploy-{unit}.sh").read_text(encoding="utf-8")
        assert f"-f, Dockerfile.{unit}," in text, unit
        name = re.search(r'^SERVICE_NAME="([^"]+)"', text, re.M)
        assert name, unit
        services[unit] = name.group(1)
    assert len(set(services.values())) == len(services), f"서비스 이름 충돌: {services}"


def test_media_image_provider_config_and_secret_are_wired():
    """장면 FAL·배경 Vertex 분기 및 장면용 FAL 키를 배포 전에 검증한다."""
    env = yaml.safe_load((ROOT / "env.production.yaml").read_text(encoding="utf-8"))
    assert env["IMAGE_PROVIDER_SCENE"] == "fal"
    assert env["IMAGE_PROVIDER_BACKGROUND"] == "vertex"
    assert env["VERTEX_IMAGE_MODEL_BACKGROUND"] == "gemini-2.5-flash-image"
    assert "IMAGE_PROVIDER_SCHENE" not in env

    text = (ROOT / "deploy-media.sh").read_text(encoding="utf-8")
    block = re.search(r'SECRETS="(.*?)"', text, re.DOTALL)
    assert block
    mounted = {
        pair.split("=", 1)[0].strip()
        for pair in block.group(1).replace("\\", "").split(",")
        if pair.strip()
    }
    assert "FAL_API_KEY" in mounted

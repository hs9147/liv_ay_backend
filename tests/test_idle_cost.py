"""유휴 비용 0 — 트래픽이 없을 때 돈이 나가지 않는다 (총괄 확정 2026-08).

`min-instances`는 **두 곳**에 적혀 있다: `deploy.sh`(수동)와 `cloudbuild.yaml`(CI).
한 곳만 고치면 다음 CI 배포가 조용히 되돌린다 — 그래서 아무 데서도 실패하지 않고
청구서에서만 드러난다. (`deploy-e2.sh`는 2026-08 폐기 — e2-micro 빌드 경로를 안 쓴다.)

대가는 콜드 스타트이고 그건 감수한 것이다. 되돌릴 이유가 생기면(개시 후 실트래픽)
여기 검사부터 고치면서 세 곳을 같이 보게 된다.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]

SHELL_SCRIPTS = ["deploy.sh", "deploy-studio.sh",
                 "deploy-universe.sh", "deploy-world.sh", "deploy-media.sh",
                 "deploy-model3d.sh"]


def test_every_deploy_script_asks_for_zero_idle_instances():
    for name in SHELL_SCRIPTS:
        text = (ROOT / name).read_text(encoding="utf-8")
        found = re.findall(r"^MIN_INSTANCES=(\d+)", text, re.MULTILINE)
        assert found, f"{name}: MIN_INSTANCES가 없다"
        assert found == ["0"], f"{name}: 유휴 인스턴스를 붙들고 있다 ({found})"


def test_ci_deploy_matches_the_scripts():
    # 손으로 배포한 값을 CI가 덮어쓰는 것이 이 파일이 있는 이유다.
    text = (ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")
    found = re.findall(r"--min-instances=(\d+)", text)
    assert found == ["0"], f"cloudbuild.yaml이 스크립트와 어긋난다 ({found})"


def test_the_deploy_script_list_is_complete():
    # 배포 단위가 늘었는데 이 검사가 모르면, 새 단위만 유휴 비용을 물 수 있다.
    on_disk = sorted(p.name for p in ROOT.glob("deploy*.sh"))
    assert on_disk == sorted(SHELL_SCRIPTS), f"배포 스크립트 목록이 어긋난다: {on_disk}"

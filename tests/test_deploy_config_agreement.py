"""수동 배포와 CI 배포가 **같은 서비스를 그린다**.

app-api는 두 곳에서 배포된다: `deploy.sh`(손)와 `cloudbuild.yaml`(CI). 두 설정이
어긋나면 **마지막에 돈 쪽이 이긴다** — 서비스가 배포할 때마다 다른 모양이 되고,
아무 데서도 실패하지 않는다. `deploy.sh`에 "cloudbuild.yaml과 반드시 동일하게
유지할 것"이라고 적혀 있었지만 지키는 것은 사람뿐이었고, 실제로 타임아웃이
100s/60s로 갈려 있었다(2026-08 발견).

여기서 보는 것은 **운영 중인 서비스의 모양을 정하는 값들**이다. 하나가 갈리면
그만큼 운영 값이 배포마다 흔들린다.
"""
import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]

# 서비스 모양을 정하는 값 — 스크립트 변수명 ↔ gcloud 플래그
SHAPE = {
    "MIN_INSTANCES": "min-instances",
    "MAX_INSTANCES": "max-instances",
    "MEMORY": "memory",
    "CPU": "cpu",
    "TIMEOUT": "timeout",
    "CONCURRENCY": "concurrency",
    "ENV_VARS_FILE": "env-vars-file",
}


def _script_vars() -> dict[str, str]:
    text = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    found = dict(re.findall(r'^([A-Z_]+)="?([^"\n#]+?)"?\s*(?:#.*)?$', text, re.MULTILINE))
    return {k: v.strip() for k, v in found.items()}


def _ci_flags() -> dict[str, list[str]]:
    steps = yaml.safe_load((ROOT / "cloudbuild.yaml").read_text(encoding="utf-8"))["steps"]
    deploy = next(s for s in steps if "deploy" in (s.get("args") or []))
    flags: dict[str, list[str]] = {}
    for arg in deploy["args"]:
        if arg.startswith("--") and "=" in arg:
            key, value = arg[2:].split("=", 1)
            flags.setdefault(key, []).append(value)
    return flags


def test_the_service_shape_matches():
    script, ci = _script_vars(), _ci_flags()
    mismatched = {
        flag: (script[var], ci.get(flag, [None])[0])
        for var, flag in SHAPE.items()
        if script.get(var) != ci.get(flag, [None])[0]
    }
    assert not mismatched, f"수동/CI 배포 설정이 갈렸다: {mismatched}"


def test_the_same_service_name_and_region():
    script, ci = _script_vars(), _ci_flags()
    steps = yaml.safe_load((ROOT / "cloudbuild.yaml").read_text(encoding="utf-8"))["steps"]
    deploy = next(s for s in steps if "deploy" in (s.get("args") or []))
    # 이름이 갈리면 두 서비스가 따로 서고, 트래픽은 한쪽에만 간다.
    assert script["SERVICE_NAME"] in deploy["args"]
    assert ci["region"] == [script["REGION"]]


def _script_secrets() -> set[str]:
    """`SECRETS="\\ ... "` 는 여러 줄이라 한 줄짜리 변수 파서로는 못 읽는다."""
    text = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    block = re.search(r'SECRETS="(.*?)"', text, re.DOTALL).group(1)
    return {pair.split("=")[0].strip()
            for pair in block.replace("\\", "").split(",") if pair.strip()}


def test_the_same_secrets_are_mounted():
    """한쪽에만 있는 시크릿은 그쪽으로 배포했을 때만 붙는다 — 기능이 배포마다 죽는다."""
    manual = _script_secrets()
    ci = {v.split("=")[0] for v in _ci_flags()["set-secrets"]}
    assert manual == ci, f"시크릿이 갈렸다: 수동만 {manual - ci}, CI만 {ci - manual}"


def test_the_internal_caller_name_matches_the_service_account():
    """이름이 갈리면 내부 호출이 전부 403이고, 멀티 배경 풀이 조용히 안 찬다.

    받는 쪽은 `INTERNAL_CALLER_SA_NAME` + 프로젝트 ID로 이메일을 만들어 대조하는데,
    부르는 쪽 토큰의 이메일은 배포 스크립트의 `SA_NAME`이 정한다. 두 값이 서로를
    모르는 채로 맞아야 통한다 — 여기서 묶어 둔다.
    """
    expected = _script_vars()["SA_NAME"]
    env = yaml.safe_load(
        (ROOT / _script_vars()["ENV_VARS_FILE"]).read_text(encoding="utf-8"))
    assert env["INTERNAL_CALLER_SA_NAME"] == expected

    # 부르는 쪽은 app-api만이 아니다 — studio-api도 에셋 생성을 넘긴다. 배포 단위가
    # 전부 같은 SA로 떠야 한 이름으로 대조가 된다.
    for script in sorted(ROOT.glob("deploy-*.sh")):
        found = dict(re.findall(
            r'^([A-Z_]+)="?([^"\n#]+?)"?\s*(?:#.*)?$',
            script.read_text(encoding="utf-8"), re.MULTILINE))
        assert found["SA_NAME"].strip() == expected, f"{script.name}의 SA가 다르다"


def test_studio_gives_up_before_cloud_run_kills_it():
    """스튜디오는 media-api를 **자기 마감보다 먼저** 포기해야 한다.

    에셋 생성은 보석을 먼저 차감하고, 실패하면 예외를 타고 환불이 돈다. 그런데
    기다리는 시간이 studio-api 자신의 요청 타임아웃과 같거나 길면, 느린 날 Cloud
    Run이 요청을 끊는 순간 **환불도 함께 죽는다** — 보석은 빠지고 그림은 없고,
    아무 데서도 실패로 잡히지 않는다.

    두 값이 서로를 모르는 채로 있어서, 어느 쪽을 건드려도 여기서 걸리게 묶는다.
    """
    from app.domains.studio.services.node_asset_service import MEDIA_CALL_TIMEOUT

    script = dict(re.findall(
        r'^([A-Z_]+)="?([^"\n#]+?)"?\s*(?:#.*)?$',
        (ROOT / "deploy-studio.sh").read_text(encoding="utf-8"), re.MULTILINE))
    request_timeout = float(script["TIMEOUT"].strip().rstrip("s"))

    assert MEDIA_CALL_TIMEOUT < request_timeout, (
        f"기다리는 시간({MEDIA_CALL_TIMEOUT}s)이 studio-api 요청 타임아웃"
        f"({request_timeout}s) 안에 들어가지 않는다 — 환불이 돌 틈이 없다")


def test_the_env_file_exists():
    # 두 배포 모두 이 파일을 실어 보낸다. 없으면 배포가 통째로 실패한다.
    env = ROOT / _script_vars()["ENV_VARS_FILE"]
    assert env.exists()
    assert isinstance(yaml.safe_load(env.read_text(encoding="utf-8")), dict)


def test_bucket_cors_covers_every_app_origin():
    """웹에서 그림 바이트를 읽으려면 그 오리진이 버킷 CORS에 있어야 한다.

    오리진을 하나 추가하고 `cors.json`을 잊으면, **그 도메인에서만** 미리보기가
    깨지고 다운로드가 실패한다 — 서버 로그에는 아무것도 안 남는다(브라우저가
    막는 것이라 요청이 서버에 오지도 않는다).
    """
    env = yaml.safe_load(
        (ROOT / _script_vars()["ENV_VARS_FILE"]).read_text(encoding="utf-8"))
    app_origins = {o.strip() for o in env["ALLOWED_ORIGINS"].split(",") if o.strip()}

    import json
    rules = json.loads((ROOT / "cors.json").read_text(encoding="utf-8"))
    allowed = {o for rule in rules for o in rule["origin"]}

    assert app_origins <= allowed, (
        f"cors.json에 없는 앱 오리진: {sorted(app_origins - allowed)}")

    # 쓰기는 Studio 웹에만 열린다. D-f 해소(총괄 2026-08)로 웹툰 페이지를 브라우저가
    # 구워 서명 URL로 올리므로 그 오리진에는 PUT이 필요하다 — 그러나 **앱 오리진은
    # 여전히 읽기 전용**이다. 앱은 올릴 일이 없고, 열어 두면 그만큼이 공격면이다.
    for rule in rules:
        methods = set(rule["method"])
        if methods <= {"GET", "HEAD"}:
            continue
        assert methods <= {"GET", "HEAD", "PUT"}, rule["method"]
        assert not (set(rule["origin"]) & app_origins), (
            f"앱 오리진에 쓰기가 열렸다: {sorted(set(rule['origin']) & app_origins)}")
        # 서명이 이 헤더를 요구한다 — 허용 목록에 없으면 브라우저가 preflight에서
        # 끊어 업로드가 시작조차 못 한다(GCS는 responseHeader를 요청 허용 헤더로도 쓴다).
        assert "x-goog-content-length-range" in rule["responseHeader"], rule["responseHeader"]

""".env.example이 실제 설정과 어긋나지 않게 고정한다.

예시 파일은 조용히 썩는다 — 설정에서 사라진 키가 남아 새 개발자가 없는 것을 설정하고
(FIREBASE_CREDENTIAL_PATH가 그랬다), 필수 키가 빠지면 서버가 뜨지 않는다. 둘 다 여기서 막는다.
"""
import re
from pathlib import Path

_CONFIG = Path(__file__).resolve().parent.parent / "app" / "core" / "config.py"
_EXAMPLE = Path(__file__).resolve().parent.parent / ".env.example"


def _declared_env_vars() -> set[str]:
    return set(re.findall(r'env="([A-Z0-9_]+)"', _CONFIG.read_text()))


def _required_env_vars() -> set[str]:
    return set(re.findall(r'Field\(\s*\.\.\.\s*,\s*env="([A-Z0-9_]+)"', _CONFIG.read_text()))


def _example_keys() -> list[str]:
    keys = []
    for line in _EXAMPLE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.append(line.split("=")[0].strip())
    return keys


def test_every_example_key_is_actually_read():
    dead = sorted(set(_example_keys()) - _declared_env_vars())
    assert not dead, f".env.example에 config가 읽지 않는 키가 있다: {dead}"


def test_required_settings_are_in_the_example():
    missing = sorted(_required_env_vars() - set(_example_keys()))
    assert not missing, f"기본값 없는 필수 설정이 .env.example에 없다: {missing}"


def test_no_key_is_listed_twice():
    keys = _example_keys()
    duplicated = sorted({k for k in keys if keys.count(k) > 1})
    assert not duplicated, f".env.example에 중복된 키: {duplicated}"


def test_credentials_are_not_configured_by_env():
    # 인증은 ADC 하나다. 키 파일 경로가 다시 들어오면 여기서 걸린다.
    text = _EXAMPLE.read_text()
    assert "FIREBASE_CREDENTIAL_PATH" not in text
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in text

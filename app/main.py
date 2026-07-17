"""uvicorn `app.main:app` 호환 셔틀 — 실제 앱 조립은 entrypoints/app_api.py (분산 체제 Step 0).

배포 단위별 entrypoint 분리(D15)를 위해 조립 로직을 entrypoints로 이전했다.
Dockerfile/기존 배포 스크립트는 계속 `app.main:app`을 바라본다.
"""
from app.entrypoints.app_api import app

__all__ = ["app"]

"""서비스끼리 부르는 법 — 키 없이, ADC로.

app-api가 media-api를 불러야 하는 자리가 있다. 사람이 부르는 것이 아니라
**서비스가 서비스를 부르는 것**이라, 들고 갈 Firebase ID 토큰이 없다.

키 파일은 만들지 않는다(총괄 확정). Cloud Run에서는 메타데이터 서버가 그 인스턴스의
서비스 계정으로 OIDC 토큰을 즉석에서 발급해 준다 — 저장할 것도, 돌릴 것도 없다.
받는 쪽은 그 토큰을 구글 공개키로 검증하고 **이메일이 우리 서비스 계정인지**까지
본다.

media-api는 앱이 직접 부르는 서비스라 `--allow-unauthenticated`로 떠 있다. 그래서
IAM이 대신 막아 주지 않고, 내부 엔드포인트는 이 검사를 스스로 걸어야 한다.

`INTERNAL_CALLER_SA`가 비어 있으면 **내부 엔드포인트는 전부 거절한다.** 설정이
빠졌을 때 열려 있는 것보다 닫혀 있는 쪽이 낫다 — 이 엔드포인트는 과금 없이 AI를
돌린다.

호출/검증 둘 다 여기 있다. audience는 양쪽이 같아야만 통하는 값이라, 두 파일에
나눠 적으면 언젠가 한쪽만 바뀐다.
"""
import asyncio
import logging

import httpx
from fastapi import Header, HTTPException
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token as google_id_token

from app.core.config import get_settings

logger = logging.getLogger(__name__)

INTERNAL_AUDIENCE = "liv-ay-internal"

# media-api의 요청 타임아웃과 맞춘다. 여기가 더 짧으면 저쪽이 굽고 있는 도중에
# 이쪽만 끊고 실패로 적는다 — 실제로는 성공한 것을 실패로 세게 된다.
#
# **다만 이건 곁가지 호출(응답을 이미 보낸 뒤)에만 맞는 값이다.** 요청 안에서
# 기다리는 쪽은 **자기 마감보다 먼저** 포기해야 한다 — 자기가 죽으면 뒷정리(보석
# 환불)도 같이 죽기 때문이다. 그런 자리는 timeout을 직접 넘긴다.
_TIMEOUT = 300.0


async def call_internal(url: str, payload: dict, timeout: float = _TIMEOUT) -> dict:
    """내부 엔드포인트를 부르고 응답을 돌려준다. **실패하면 던진다.**

    사용자가 결과를 기다리는 자리(스튜디오 에셋 생성)가 이걸 쓴다 — 거기서는 실패가
    보석 환불까지 이어져야 해서, 삼키면 안 된다. 그래서 **timeout도 그 자리가
    정한다**: 부르는 서비스의 요청 타임아웃보다 짧아야 환불이 돌 틈이 남는다.
    """
    token = await asyncio.to_thread(
        google_id_token.fetch_id_token, GoogleRequest(), INTERNAL_AUDIENCE)
    async with httpx.AsyncClient(timeout=timeout) as client:
        res = await client.post(
            url, json=payload, headers={"Authorization": f"Bearer {token}"})
    res.raise_for_status()
    return res.json()


async def call_internal_quietly(url: str, payload: dict) -> None:
    """곁가지 호출 — **실패해도 던지지 않고 남긴다.**

    응답을 막지 않는 백그라운드 작업이 쓴다. 예외를 올려 봐야 받을 사람이 없다.
    대신 error로 남긴다 — 조용히 사라지면 캐시가 영영 안 찬다.
    """
    try:
        await call_internal(url, payload)
    except Exception as e:                                   # noqa: BLE001
        logger.error(f"Internal call failed: {url}: {e}")


def _expected_caller() -> str | None:
    """허용된 서비스 계정 이메일. 이름이 설정돼 있지 않으면 None."""
    s = get_settings()
    name = s.internal_caller_sa_name
    return f"{name}@{s.gcp_project_id}.iam.gserviceaccount.com" if name else None


async def verify_internal_caller(
    authorization: str = Header(..., description="Bearer {Google OIDC ID Token}")
) -> str:
    """내부 호출인지 확인하고 부른 서비스 계정 이메일을 돌려준다."""
    expected = _expected_caller()
    if not expected:
        logger.error("INTERNAL_CALLER_SA_NAME not configured — internal endpoint refused")
        raise HTTPException(status_code=403, detail="Internal calls not configured")

    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header format")

    try:
        info = await asyncio.to_thread(
            google_id_token.verify_oauth2_token,
            authorization.split("Bearer ")[1], GoogleRequest(), INTERNAL_AUDIENCE)
    except Exception as e:                                   # noqa: BLE001
        logger.warning(f"Internal token verification failed: {e}")
        raise HTTPException(status_code=401, detail="Invalid internal token")

    email = info.get("email")
    if email != expected or not info.get("email_verified"):
        logger.warning(f"Internal call from unexpected caller: {email}")
        raise HTTPException(status_code=403, detail="Not an internal caller")
    return email

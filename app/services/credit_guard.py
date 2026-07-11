"""
크레딧 선차감-자동환불 가드.

"선차감 → try/except로 개별 환불" 패턴이 라우트/서비스마다 복붙되면서
예외 타입 누락 등으로 환불이 새는 것을 막기 위해 중앙화한다.
CreditEngine 자체는 변경하지 않는다.

적용 대상: 예외 = 실패 = 전액 환불이 성립하는 단순 과금 경로 (TTS, BGM).
적용하지 않는 곳:
- image/video 생성 — safety 분류 + 환불 + AppError 변환을 이미
  handle_generation_failure(image_gen_service.py)로 중앙화함
- game_service — warning_message 시 성공 경로에서도 환불하는 조건부
  비즈니스 규칙이라 예외 기반 가드와 의미가 다름
- content_stream — 사용자 취소 시 의도적으로 환불하지 않음

한계(기존 패턴과 동일): 차감과 환불 사이에 프로세스가 죽으면 환불되지
않는다. 완전한 hold/settle 패턴은 필요해지면 도입.
"""
import logging
from contextlib import asynccontextmanager
from typing import Optional

from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine

logger = logging.getLogger(__name__)


@asynccontextmanager
async def charge(
    engine: CreditEngine,
    uid: str,
    amount: int,
    currency: str,
    tx_type: TransactionType,
    refund_type: TransactionType,
    *,
    content_id: Optional[str] = None,
):
    """amount(양수)만큼 선차감하고, with 블록에서 예외가 나가면 자동 환불한다.

    - 차감 자체의 실패(잔액 부족 등)는 그대로 전파 (환불 없음)
    - 블록 예외 시 짝 refund_type으로 환불 후 원 예외 재전파
      (CancelledError 포함 — 중단된 작업에 과금하지 않는다)
    - 환불 실패는 원 예외를 가리지 않도록 에러 로그만 남긴다
    - yield 값: 차감 트랜잭션 dict (tx_id, balance_after 등)
    """
    if currency not in ("coin", "gem"):
        raise ValueError(f"unsupported currency: {currency}")

    def _apply(signed_amount: int, t: TransactionType) -> dict:
        if currency == "coin":
            return engine.apply_coin(
                uid=uid, amount=signed_amount, tx_type=t, content_id=content_id
            )
        return engine.apply_gem(
            uid=uid, amount=signed_amount, rate=0, tx_type=t, content_id=content_id
        )

    tx = _apply(-amount, tx_type)
    try:
        yield tx
    except BaseException:
        try:
            _apply(amount, refund_type)
            logger.info(
                f"credit auto-refund: uid={uid} {currency} +{amount} "
                f"({refund_type.value}, orig_tx={tx['tx_id']})"
            )
        except Exception as refund_err:
            logger.error(
                f"CREDIT REFUND FAILED: uid={uid} {currency} +{amount} "
                f"({refund_type.value}, orig_tx={tx['tx_id']}): {refund_err}"
            )
        raise

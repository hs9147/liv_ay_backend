"""
크레딧 차감/환불 단일 primitive.

"선차감 → 실패 시 환불" 패턴이 라우트/서비스마다 복붙되면서 예외 타입 누락 등으로
환불이 새는 것을 막기 위해, **환불 코드 경로를 하나(`refund_credit`)로** 모은다.
CreditEngine 자체는 변경하지 않는다.

세 가지 상위 래퍼가 이 primitive를 공유한다(래퍼는 상황별로 유지):
- `charge` (컨텍스트 매니저): 예외 = 실패 = 전액 환불이 성립하는 단순 과금(TTS, BGM).
- `handle_generation_failure` (image_gen_service): image/video — safety 분류 +
  AppError 변환 + 환불. 환불만 `refund_credit`에 위임.
- 인라인(content_stream, game custom-name): SSE 수명주기나 취소 정책이 달라 자체
  try/except를 유지하되, 실제 환불 호출은 `refund_credit`로 통일.

## 취소(cancel) 시 환불 정책 (경로별로 다르며, 의도적)
- `charge` (TTS/BGM 등 단발 awaited 작업): 취소=CancelledError 포함 모든 예외에
  환불한다. 작업이 완료되지 않았고 부분 비용이 없기 때문.
- 스트리밍 AI(content_stream 추출/에피소드): 취소 시 **환불하지 않는다**. AI 호출이
  이미 시작돼 비용이 발생했기 때문. 구현상 `except Exception`만 잡아 환불하고,
  BaseException인 `asyncio.CancelledError`는 통과시켜 환불을 건너뛴다.
새 과금 경로를 추가할 때 위 둘 중 어느 쪽인지 정하고 해당 패턴을 따를 것.

한계(기존 패턴과 동일): 차감과 환불 사이에 프로세스가 죽으면 환불되지 않는다.
완전한 hold/settle 패턴은 필요해지면 도입.
"""
import logging
from contextlib import asynccontextmanager
from typing import Optional

from app.models.transaction import TransactionType
from app.services.credit_engine import CreditEngine

logger = logging.getLogger(__name__)


def apply_credit(
    engine: CreditEngine,
    uid: str,
    signed_amount: int,
    currency: str,
    tx_type: TransactionType,
    *,
    content_id: Optional[str] = None,
) -> dict:
    """coin/gem 증감 단일 진입점. 음수=차감, 양수=환불/적립. tx dict 반환."""
    if currency == "coin":
        return engine.apply_coin(
            uid=uid, amount=signed_amount, tx_type=tx_type, content_id=content_id
        )
    if currency == "gem":
        return engine.apply_gem(
            uid=uid, amount=signed_amount, rate=0, tx_type=tx_type, content_id=content_id
        )
    raise ValueError(f"unsupported currency: {currency}")


def refund_credit(
    engine: CreditEngine,
    uid: str,
    amount: int,
    currency: str,
    refund_type: TransactionType,
    *,
    content_id: Optional[str] = None,
    orig_tx_id: Optional[str] = None,
) -> None:
    """환불(양수 amount)의 단일 진입점. 모든 환불 경로가 이 함수를 거친다.
    환불 실패는 원 예외/흐름을 가리지 않도록 크게 로깅만 하고 삼킨다
    (여기가 향후 환불 실패 알림을 붙일 단 하나의 지점)."""
    try:
        apply_credit(engine, uid, abs(amount), currency, refund_type, content_id=content_id)
        logger.info(
            f"credit refund: uid={uid} {currency} +{abs(amount)} "
            f"({refund_type.value}, orig_tx={orig_tx_id})"
        )
    except Exception as e:
        logger.error(
            f"CREDIT REFUND FAILED: uid={uid} {currency} +{abs(amount)} "
            f"({refund_type.value}, orig_tx={orig_tx_id}): {e}"
        )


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
    - yield 값: 차감 트랜잭션 dict (tx_id, balance_after 등)
    """
    tx = apply_credit(engine, uid, -amount, currency, tx_type, content_id=content_id)
    try:
        yield tx
    except BaseException:
        refund_credit(
            engine, uid, amount, currency, refund_type,
            content_id=content_id, orig_tx_id=tx["tx_id"],
        )
        raise

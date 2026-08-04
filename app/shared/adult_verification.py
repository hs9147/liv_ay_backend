"""성인 인증 제공사 어댑터 포트.

한국의 성인 인증은 방통위 지정 본인확인기관을 거쳐야 하고, 제공사마다 요청
서명·콜백 포맷·복호화 방식이 전부 다르다. 제공사가 정해지기 전에 특정 규격을
코드에 박으면 계약이 바뀔 때 버리는 코드가 된다. 그래서 서버가 필요로 하는
최소 계약만 여기 정의하고, 실제 클라이언트는 계약 후 register_provider로
끼운다.

서버가 제공사에게 요구하는 것은 두 가지뿐이다.
  - 인증 세션 시작 → 사용자가 이동할 URL
  - 인증 결과 조회 → 생년월일(과 본인 식별자)

**나이 판정은 서버가 한다.** 제공사가 "성인이다"라고 알려주는 값을 그대로
믿으면, 그 필드 하나가 콜백 위조의 표적이 된다. 생년월일을 받아 서버가
직접 계산한다.
"""
from dataclasses import dataclass
from datetime import date
from typing import Optional, Protocol

# 청소년보호법상 "청소년"은 만 19세가 되는 해의 1월 1일을 맞은 사람을 제외한다.
# 즉 생일이 지나지 않았어도 그 해 1월 1일부터 성인으로 본다(연 나이 기준).
ADULT_AGE = 19


@dataclass(frozen=True)
class VerificationResult:
    """제공사가 돌려준 인증 결과. 서버는 이 값으로만 판단한다."""
    birth_date: date
    # 제공사가 주는 본인 식별값(CI/DI 등). 같은 사람이 여러 계정으로
    # 중복 인증하는 것을 막는 데 쓴다. 없으면 None.
    identity_key: Optional[str] = None


class AdultVerificationProvider(Protocol):
    def start(self, uid: str, verification_id: str, method: str) -> str:
        """인증 세션을 열고 사용자가 이동할 URL을 반환한다."""
        ...

    def fetch_result(self, verification_id: str) -> Optional[VerificationResult]:
        """인증 결과를 제공사에 조회한다. 아직 완료 전이면 None.

        콜백 본문을 믿지 않고 이 조회로 확정한다 — 콜백은 '결과가 나왔다'는
        신호일 뿐이고, 진실은 제공사에게 되물어 확인한다."""
        ...

    def verify_callback_signature(self, raw_body: bytes, headers: dict) -> bool:
        """콜백이 제공사가 보낸 것인지 검증한다."""
        ...


_provider: Optional[AdultVerificationProvider] = None


def register_provider(provider: AdultVerificationProvider) -> None:
    global _provider
    _provider = provider


def get_provider() -> Optional[AdultVerificationProvider]:
    """등록된 제공사. 미계약 상태에서는 None이다.

    호출부는 None을 '통과'로 해석하면 안 된다 — 성인 인증을 못 하는 상태이지
    성인임이 확인된 상태가 아니다. fail closed로 다뤄야 한다."""
    return _provider


def is_adult(birth_date: date, today: Optional[date] = None) -> bool:
    """연 나이 기준 성인 여부. 제공사 값이 아니라 서버가 직접 계산한다."""
    ref = today or date.today()
    return ref.year - birth_date.year >= ADULT_AGE

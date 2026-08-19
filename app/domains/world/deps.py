"""World 접근 게이트 — 전 world 라우트 공통 의존성.

liv_ay_world(Unity 앱)가 부르는 API다. studio와 달리 **Pro 구독 게이트가 아니다** —
플레이어 앱이므로 인증된 사용자면 된다 (분산 체제 규칙 3: 인증은 각 서비스가 Firebase
ID Token으로 자체 검증, 게이트웨이 없음).

`require_world_actor`는 지금 인증만 확인한다. **세계 소유·위임 판정은 세계 레지스트리가
생길 때 여기에 붙는다** (liv_ay_world D-3 ③ — 도미너스는 자기 세계, 미니스터는 위임받은
세계, 비아토레는 공개된 세계). 게이트를 미리 두는 이유는 라우트 열거 테스트가
"게이트 없는 world 라우트"를 잡게 하기 위함이다 — 나중에 판정을 채워도 라우트를
빠뜨리지 않는다.
"""
from fastapi import Depends

from app.core.dependencies import AuthenticatedUser, get_admin_user, get_current_user


def require_world_actor(
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    return user


def require_world_operator(
    user: AuthenticatedUser = Depends(get_admin_user),
) -> AuthenticatedUser:
    """운영 판단을 하는 자리. **플레이어가 아니다.**

    하역 정책은 "서버 최적화가 월드의 소멸을 주관한다"의 구현이므로 그 대상 목록은
    특정 사용자의 것이 아니라 **전체 세계**를 훑는다. 플레이어 게이트로 열면 남의
    세계 목록·소유자·활동 시각이 그대로 새므로 관리자 게이트를 쓴다.
    """
    return user

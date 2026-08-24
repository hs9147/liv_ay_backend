"""멀티 배경 갱신 포트 — media → game 역참조를 뒤집는다.

media가 장면 이미지를 만들고 나면 **그 방 사람들 화면의 배경**이 바뀌어야 한다. 그
저장 위치(`multiInstances/{id}/display_scenes/{uid}`)는 game의 것이고, media가 그 경로를
직접 만들면 **저장 구조가 두 도메인에 적혀 있게 된다** — game이 구조를 바꿔도 media는
모르고, 조용히 엉뚱한 자리에 쓴다.

`content_publishing`과 같은 모양이다: 구현은 game이 자기를 등록하고, media는 이 포트만
안다. 의존 방향이 media → shared ← game 으로 뒤집힌다.

등록은 party_service가 import되는 시점에 일어난다 — 앱이 뜨면 등록도 끝나 있다.
**등록되지 않았으면 조용히 넘긴다.** 배경 갱신은 이미지 생성의 곁가지라, 없는 조립
때문에 그림 생성 자체를 실패시킬 이유가 없다(예: media-api만 띄운 배포 단위).
"""
import logging
from typing import Callable, Optional, Protocol

from google.cloud.firestore import Client

logger = logging.getLogger(__name__)


class MultiBackgroundUpdater(Protocol):
    def __call__(
        self, db: Client, instance_id: str, uid: str, image_url: str
    ) -> None: ...


_updater: Optional[MultiBackgroundUpdater] = None


def register_multi_background_updater(fn: MultiBackgroundUpdater) -> None:
    global _updater
    _updater = fn


def update_multi_background(
    db: Client, instance_id: str, uid: str, image_url: str
) -> None:
    """요청한 사람의 display_scene 배경을 갱신한다.

    실패해도 던지지 않는다 — 그림은 이미 만들어졌고, 배경이 한 박자 늦게 반영되는
    것보다 생성 전체가 실패하는 쪽이 나쁘다.
    """
    if _updater is None:
        logger.debug("multi background updater not registered — skipped")
        return
    try:
        _updater(db, instance_id, uid, image_url)
    except Exception as e:                           # noqa: BLE001
        logger.warning(f"Failed to update multi background_image_url: {e}")

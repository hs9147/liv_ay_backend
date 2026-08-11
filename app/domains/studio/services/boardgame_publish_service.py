"""보드게임 발행 — 초안 정의를 불변 패키지 버전으로 굳힌다.

이것이 Studio와 Unity Runtime을 잇는 유일한 경로다 (unity-runtime-impl-final §2
레이어 1: "Game Package 수신"). 초안은 편집 중에 계속 움직이므로 런타임이 그걸 직접
받으면 같은 game_id가 어제와 오늘 다른 게임이 된다 — 리플레이도 정합성도 그 위에서는
성립하지 않는다. 그래서 발행은 **그 시점의 정의를 통째로 복사해 버전 번호를 붙이고,
그 문서는 다시 쓰지 않는다.** 초안을 고친 뒤 다시 발행하면 버전이 하나 올라간다.

**발행만이 스키마를 본다.** 초안 저장소(boardgame_service)는 여전히 불투명하다 —
깨진 초안이 저장되는 것은 사양이다. 반면 발행된 패키지는 남의 런타임이 받아 실행하므로,
스키마조차 통과 못 하는 정의를 그 경로로 내보낼 이유가 없다.

참조 무결성은 **여기서 보지 않는다.** 그건 규칙 의미론이고, 의미론 구현은 TS 참조
엔진과 C# 런타임 둘로 끝나야 한다(B3). 편집기가 계약 Loader로 실시간 린트하고,
런타임 Loader가 실행 직전에 다시 검증한다. contract/README.md 참조.
"""
import logging
from datetime import datetime, timezone

from google.cloud.firestore import Client
from jsonschema import Draft7Validator

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.contract import CONTRACT_VERSION, game_definition_schema

logger = logging.getLogger(__name__)

PACKAGES = "boardgame_packages"

# 오류를 몇 개까지 돌려줄지. 전부 실어 보내면 스키마 하나 틀렸을 때 수백 줄이 나온다.
MAX_FAULTS = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _package_id(game_id: str, version: int) -> str:
    return f"{game_id}:{version}"


def schema_faults(definition) -> list[dict]:
    """계약 스키마 위반 목록. 편집기가 보여줄 수 있도록 경로와 문구를 그대로 싣는다."""
    validator = Draft7Validator(game_definition_schema())
    faults = []
    for error in sorted(validator.iter_errors(definition), key=lambda e: list(e.absolute_path)):
        faults.append({
            "path": "/" + "/".join(str(p) for p in error.absolute_path),
            "message": error.message,
        })
        if len(faults) >= MAX_FAULTS:
            break
    return faults


class BoardgamePublishService:
    def __init__(self, db: Client):
        self.db = db

    def publish(self, uid: str, game_id: str) -> dict:
        doc_ref = self.db.collection("studio_boardgames").document(game_id)
        snapshot = doc_ref.get()
        if not snapshot.exists:
            raise AppError("STUDIO_BOARDGAME_NOT_FOUND")
        game = snapshot.to_dict() or {}
        if game.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")

        definition = game.get("definition")
        faults = schema_faults(definition)
        if faults:
            raise AppError("STUDIO_BOARDGAME_INVALID", faults=faults)

        version = int(game.get("published_version") or 0) + 1
        now = _now()
        package = {
            "game_id": game_id,
            "version": version,
            "owner_uid": uid,
            "name": game.get("name"),
            "definition": definition,
            "contract_version": CONTRACT_VERSION,
            "published_at": now,
        }
        self.db.collection(PACKAGES).document(_package_id(game_id, version)).set(package)
        doc_ref.update({"published_version": version, "published_at": now})
        logger.info("boardgame published game_id=%s version=%s", game_id, version)
        return package

    def get_package(self, game_id: str, version: int | None = None) -> dict:
        """발행된 패키지. version 생략 시 최신.

        최신 포인터는 초안 문서가 들고 있다 — 정렬 질의를 쓰지 않는 것은 버전이
        단조 증가하는 정수라 좌표를 계산할 수 있기 때문이고, 그래야 읽기가 문서
        하나로 끝난다.
        """
        if version is None:
            snapshot = self.db.collection("studio_boardgames").document(game_id).get()
            game = snapshot.to_dict() if snapshot.exists else None
            version = int((game or {}).get("published_version") or 0)
            if not version:
                raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")

        snapshot = self.db.collection(PACKAGES).document(_package_id(game_id, version)).get()
        if not snapshot.exists:
            raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")
        return snapshot.to_dict() or {}

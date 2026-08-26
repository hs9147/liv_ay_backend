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
from google.cloud.firestore_v1.base_query import FieldFilter
from jsonschema import Draft7Validator

from app.core.errors import AppError, AppPermissionError
from app.domains.studio.contract import CONTRACT_VERSION, game_definition_schema
from app.domains.studio.services.boardgame_rating_service import aggregate_of

logger = logging.getLogger(__name__)

PACKAGES = "boardgame_packages"

# 기본값은 비공개다. 발행은 판을 굳히는 일이지 내보내는 일이 아니다.
VISIBILITIES = ("private", "public")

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

    def set_visibility(self, uid: str, game_id: str, visibility: str) -> dict:
        """공개 전환. 발행과 별개다 — 발행은 판을 굳히는 일이고, 이건 게임 섹션에
        내보내는 일이다.

        발행하지 않은 작업은 공개할 수 없다. 공개 목록이 가리킬 대상이 없기 때문이지,
        정책이 아니다.
        """
        if visibility not in VISIBILITIES:
            raise AppError("STUDIO_BOARDGAME_BAD_VISIBILITY", visibility=visibility)

        doc_ref = self.db.collection("studio_boardgames").document(game_id)
        snapshot = doc_ref.get()
        if not snapshot.exists:
            raise AppError("STUDIO_BOARDGAME_NOT_FOUND")
        game = snapshot.to_dict() or {}
        if game.get("owner_uid") != uid:
            raise AppPermissionError("ACCESS_DENIED")
        if visibility == "public" and not int(game.get("published_version") or 0):
            raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")

        doc_ref.update({"visibility": visibility})
        logger.info("boardgame visibility game_id=%s visibility=%s", game_id, visibility)
        return {"game_id": game_id, "visibility": visibility}

    def list_public(self) -> list[dict]:
        """게임 섹션에 뜨는 목록 — 공개로 전환된 작업만.

        비공개가 기본값이므로 여기 없는 것이 정상 상태다.
        """
        query = self.db.collection("studio_boardgames").where(
            filter=FieldFilter("visibility", "==", "public"))
        games = []
        for doc in query.stream():
            game = doc.to_dict() or {}
            version = int(game.get("published_version") or 0)
            if not version:
                # 발행을 되돌린 경우. 가리킬 판이 없으면 목록에 낼 것도 없다.
                continue
            games.append({
                "game_id": game.get("game_id"),
                # 작업실 라벨. 작가가 생성 다이얼로그에 친 단일 문자열이고 번역이 없다.
                # 아래 names가 비었을 때의 폴백으로만 남는다.
                "name": game.get("name"),
                # **화면에 뜨는 제목.** 계약의 metadata.name은 로케일 맵이고
                # (game-definition.schema.json — "Localized display name"), 발행은
                # 스키마를 통과해야 하므로 공개된 게임은 예외 없이 이것을 갖는다.
                # 여기서 고르지 않고 맵째 보내는 이유: 고르는 일이 서버에 있으면
                # 언어를 바꿀 때마다 목록을 다시 받아야 한다. 룰북은 산문을 서버가
                # 만들어서 locale이 서버에 있어야 하지만, 이름은 완성된 문자열
                # 둘 중 하나를 고르는 일뿐이다.
                #
                # 발행된 패키지가 아니라 **초안의 정의**에서 읽는다. 지금 name도
                # 초안 문서의 것이라 작가가 고치면 목록이 곧바로 따라간다 — 그
                # 성질을 바꾸지 않는다. 이름이 발행 시점에 얼어붙으면 오타를 고쳐도
                # 다시 발행할 때까지 목록에 남는다.
                "names": ((game.get("definition") or {}).get("metadata") or {}).get("name") or {},
                "owner_uid": game.get("owner_uid"),
                "version": version,
                "published_at": game.get("published_at"),
                # 사람이 매긴 평가는 공개다. 에디터의 자동 평가는 여기 없다 — 그건
                # 작가만 보는 것이고 서버로 오지도 않는다.
                "rating": aggregate_of(game),
            })
        games.sort(key=lambda g: g["published_at"] or "", reverse=True)
        return games

    def get_public_package(self, game_id: str) -> dict:
        """공개 게임의 최신 패키지 — **신원 없이** 읽는다.

        비공개는 통과하지 못한다: 요청자 uid가 비어 있으면 owner_uid와 같아질 수 없다.
        빈 문자열을 넘기는 대신 이 이름을 두는 이유는, 부르는 쪽이 "인증을 빠뜨린 것"이
        아니라 "인증 없이 읽는 자리"라는 것을 코드에서 읽히게 하기 위해서다.
        """
        return self.get_package(game_id, requester_uid="")

    def get_package(self, game_id: str, requester_uid: str, version: int | None = None) -> dict:
        """발행된 패키지. version 생략 시 최신.

        비공개 작업은 주인만 받는다 — 그러지 않으면 "비공개"가 id를 모르기만 바라는
        상태가 된다. 주인이 통과하는 것은 공개 전에 런타임에서 자기 게임을 돌려봐야
        하기 때문이다.

        최신 포인터는 초안 문서가 들고 있다 — 정렬 질의를 쓰지 않는 것은 버전이
        단조 증가하는 정수라 좌표를 계산할 수 있기 때문이고, 그래야 읽기가 문서
        하나로 끝난다.
        """
        snapshot = self.db.collection("studio_boardgames").document(game_id).get()
        game = (snapshot.to_dict() or {}) if snapshot.exists else {}
        if game.get("visibility") != "public" and game.get("owner_uid") != requester_uid:
            # 존재 여부까지 감춘다: 남의 비공개 작업은 "없는 것"으로 보인다.
            raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")

        if version is None:
            version = int(game.get("published_version") or 0)
            if not version:
                raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")

        snapshot = self.db.collection(PACKAGES).document(_package_id(game_id, version)).get()
        if not snapshot.exists:
            raise AppError("STUDIO_BOARDGAME_NOT_PUBLISHED")
        return snapshot.to_dict() or {}

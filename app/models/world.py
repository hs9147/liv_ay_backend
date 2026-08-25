"""liv_ay_world ↔ world-api 계약 모델.

정본은 liv_ay_world 저장소의 JSON Schema다 — 여기 모델은 그 스키마를 따른다:
`schemas/story-adapter/event-report.schema.json` (EventReport v1).
스키마가 바뀌면 이 모델도 함께 바꾼다.
"""
from datetime import datetime

from pydantic import BaseModel, Field


class WorldReportedEvent(BaseModel):
    """event-filter.json의 `pass`를 통과한 이벤트 1건."""
    seq: int
    tick: int
    type: str = Field(min_length=1)
    entity: str | None = None
    x: int | None = None
    y: int | None = None
    data: dict[str, str] | None = None


class WorldRegionBrief(BaseModel):
    """장면이 열릴 곳을 고르는 데 필요한 최소치.

    **지도 전체가 아니다.** 칸 배치는 world가 저작된 등장 지점에서 하므로 차단 셀도
    크기도 필요 없다. 이만큼이면 작아서 요청마다 실어 보낼 수 있고, 그래서 서버가
    지도를 저장하지 않아도 된다 — 저장하면 편집한 순간부터 낡는다.
    """
    regionId: str = Field(min_length=1)
    description: str = ""


class WorldScenePayloadRequest(BaseModel):
    sessionId: str = Field(min_length=1)
    regions: list[WorldRegionBrief] = Field(min_length=1)


class WorldEventReport(BaseModel):
    """앱 셸 → world-api 이벤트 보고.

    `fromSeq` 초과 ~ `toSeq` 이하 구간이다. `summary`는 `summaryOnly` 이벤트의
    타입별 개수이며 개별 항목은 오지 않는다 (ENTITY_MOVED는 Tick마다 대량 발생).
    """
    worldId: str = Field(min_length=1)
    fromSeq: int = Field(ge=0)
    toSeq: int = Field(ge=0)
    events: list[WorldReportedEvent] = Field(default_factory=list)
    summary: dict[str, int] = Field(default_factory=dict)


class WorldEventReportResult(BaseModel):
    """수신 결과.

    `storedToSeq`는 서버가 아는 커서다. 앱 셸이 자기 커서와 대조해 발산을 알 수 있다.
    `gapDetected`는 이번 보고의 `fromSeq`가 서버 커서보다 앞선 경우다 — 그 사이 구간이
    유실됐다는 뜻이고(이벤트 링버퍼가 한 바퀴 돌았거나 전송이 빠졌다) **서버는 메울 수
    없다.** 알려서 전송 주기를 조정하게 한다.
    """
    accepted: bool
    storedToSeq: int
    gapDetected: bool = False
    duplicate: bool = False


# ── 세계 레지스트리 (D-3) ──────────────────────────────────────────
#
# studio의 `world` 노드가 worldId의 **원본**이고, 여기 레코드는 그 세계의 **런타임 상태**다
# (살아 있나 · 누가 소유·위임받았나 · 어디서 분기됐나). 둘은 같은 목록이 아니다.

class WorldVisibility:
    PRIVATE = "private"      # 소유자와 미니스터만
    PUBLIC = "public"        # 비아토레가 들어올 수 있다
    ALL = (PRIVATE, PUBLIC)


class WorldLifecycle:
    LIVE = "live"            # 메모리에 있다
    UNLOADED = "unloaded"     # 하역됨 — 부활 후 진입 (D-3 ②)
    ALL = (LIVE, UNLOADED)


class WorldRecord(BaseModel):
    worldId: str = Field(min_length=1)
    ownerUid: str = Field(min_length=1)
    """위임받은 관리자(미니스터)의 uid. 소유자는 포함하지 않는다."""
    ministers: list[str] = Field(default_factory=list)
    visibility: str = WorldVisibility.PRIVATE
    lifecycle: str = WorldLifecycle.LIVE
    """분기 부모의 worldId. 최초 세계는 None (R-5 계보)."""
    parentWorldId: str | None = None


class WorldRegisterRequest(BaseModel):
    worldId: str = Field(min_length=1)
    visibility: str = WorldVisibility.PRIVATE
    parentWorldId: str | None = None


class WorldOccupancy(BaseModel):
    """어느 사용자가 어느 세계에 있는가.

    **한 사용자의 재실은 한 세계뿐이다** — 이것이 R-13(비아토레는 유일하다)의 서버 측
    표현이다. 문서 ID를 uid로 두어 그 불변식을 저장 구조가 강제한다: 진입은 문서 1건
    덮어쓰기이므로 "두 세계에 동시에 있는" 중간 상태가 존재하지 않는다.
    """
    uid: str = Field(min_length=1)
    worldId: str = Field(min_length=1)


class WorldEnterResult(BaseModel):
    """진입 결과. `leftWorldId`가 있으면 그 세계에서 빠져나온 것이다 (= 이동)."""
    worldId: str
    leftWorldId: str | None = None


class WorldUnloadCandidate(BaseModel):
    """하역해도 되는 세계 하나. `idleSeconds`가 클수록 먼저 내린다."""
    worldId: str
    ownerUid: str
    lastReportAt: datetime
    idleSeconds: int


class WorldUnloadPlan(BaseModel):
    """무엇을 내릴지 고른 결과. **고르기만 한다** — 실행은 런타임이다.

    스냅샷을 들고 있는 쪽이 클라이언트이므로(`WorldArchive.Unload`) 서버는 대상을 고르고
    전이를 검증할 뿐이다. 이 응답을 받은 런타임이 각 세계를 내리고
    `POST /world/worlds/{worldId}/unload`로 보고한다.
    """
    idleAfterSeconds: int
    scanned: int
    candidates: list[WorldUnloadCandidate]

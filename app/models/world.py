"""liv_ay_world ↔ world-api 계약 모델.

정본은 liv_ay_world 저장소의 JSON Schema다 — 여기 모델은 그 스키마를 따른다:
`schemas/story-adapter/event-report.schema.json` (EventReport v1).
스키마가 바뀌면 이 모델도 함께 바꾼다.
"""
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

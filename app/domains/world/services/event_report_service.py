"""이벤트 보고 수신 — Firestore에 적재한다.

**story_manager를 직접 부르지 않는다.** 분산 체제 규칙상 서비스 간 동기 HTTP와 도메인 간
직접 import가 금지돼 있으므로, 공유 데이터 계층(Firestore)에 쓰고 소비 측이 읽는다.

레이아웃:
    world_event_reports/{worldId}/reports/{toSeq}   보고 1건 (toSeq가 문서 ID = 멱등)
    world_event_reports/{worldId}                   커서 문서 (lastToSeq, lastReportAt)

`toSeq`를 문서 ID로 쓰는 이유: 앱 셸이 재전송해도 같은 문서에 덮어써 중복이 생기지
않는다. 커서 갱신은 전진할 때만 한다 — 늦게 도착한 보고가 커서를 되돌리지 않는다.
"""
import logging
from datetime import datetime, timezone

from app.models.world import WorldEventReport, WorldEventReportResult

logger = logging.getLogger(__name__)

COLLECTION = "world_event_reports"


class WorldEventReportService:
    def __init__(self, db):
        self._db = db

    def ingest(self, report: WorldEventReport, uid: str) -> WorldEventReportResult:
        world_ref = self._db.collection(COLLECTION).document(report.worldId)
        snapshot = world_ref.get()
        stored = (snapshot.to_dict() or {}).get("lastToSeq", 0) if snapshot.exists else 0

        # 보고 구간이 서버 커서보다 앞서 시작하면 그 사이가 비었다 — 서버는 메울 수 없다.
        gap = report.fromSeq > stored
        # 이미 반영된 구간의 재전송. 멱등하게 다시 써도 되지만 커서는 전진시키지 않는다.
        duplicate = report.toSeq <= stored

        world_ref.collection("reports").document(str(report.toSeq)).set({
            "uid": uid,
            "fromSeq": report.fromSeq,
            "toSeq": report.toSeq,
            "events": [e.model_dump(exclude_none=True) for e in report.events],
            "summary": report.summary,
        })

        if not duplicate:
            # `lastReportAt`은 하역 정책의 유일한 활동 신호다 (아래). 커서 쓰기에 얹으므로
            # **추가 쓰기가 없다** — 보고가 5초 주기임을 생각하면 별도 문서에 찍는 것과
            # 비용 차이가 크다.
            world_ref.set({
                "worldId": report.worldId,
                "lastToSeq": report.toSeq,
                "lastReportAt": datetime.now(timezone.utc),
            }, merge=True)
            stored = report.toSeq

        if gap:
            logger.warning(
                "world event report gap: world=%s stored=%s fromSeq=%s",
                report.worldId, snapshot.to_dict() if snapshot.exists else None, report.fromSeq,
            )

        return WorldEventReportResult(
            accepted=True, storedToSeq=stored, gapDetected=gap, duplicate=duplicate,
        )

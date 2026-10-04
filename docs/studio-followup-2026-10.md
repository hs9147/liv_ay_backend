# Studio 후속 구현

## 자기 노드 포크

`POST /api/v1/studio/nodes/{node_id}/fork`는 활성 Pro 작가의 소유 노드만 복사한다.
`base_updated_at`이 현재 저장본과 다르면 409로 거절한다. 선택적인 `version_no`로
과거 저장본을 복사할 수 있다. 새 ID, 버전 1, 비공개 라이선스와 독립적인 씬 본문을
만들며 `origin.forked_from`, `at_version`, `at_updated_at`을 서버가 기록한다.
기존 AI 출처는 보존하고 발행 이력·번역 사본은 복사하지 않는다. 참조 노드를 재귀로
복사하지 않으므로 Work의 참조는 기존 노드에 계속 연결된다.

## VN 초안 실행

- 시작: `POST /api/v1/studio/vn-preview/works/{work_id}/start`
- 진행/현재 장면 재조회: `POST /api/v1/studio/vn-preview/sessions/{session_id}/next`
- 종료: `DELETE /api/v1/studio/vn-preview/sessions/{session_id}`

Studio가 소유권을 확인한 Work·사건·씬·등장인물을 기존 발행 매핑으로 변환하고,
composition root가 content 정규화와 기존 GameService를 연결한다. 도메인 간 직접
import를 추가하지 않는다. 별도의 VN 규칙·생성기를 만들지 않는다.

입력은 `studioVnDrafts`에 400KB 이하의 고정 사본으로 저장되고, 게임 실행기의
`studioVnSessions`는 일반 `gameSessions`·발행 콘텐츠와 분리된다. 테스트는 1인 모드다.
첫 장면은 무료지만 GAME_NEXT 일일 AI 한도를 확인하고 사용량을 기록한다.
후속 선택·직접 입력은 기존 코인 비용·제재·AI 한도·환불 판정을 사용한다.
흥행 지표·플레이 보상·작가 정산은 저작 테스트에서 발생하지 않는다.

세션과 사본은 24시간 이후 읽기를 거절한다. 같은 Work 재시작, 명시적 종료,
기존 매시간 아카이브 작업의 만료 배치(컬렉션별 최대 100개), 탈퇴·아카이브에서
사본과 하위 턴 이력을 지운다. 데이터베이스 TTL 정책을 전제로 하지 않는다.
시작 실패에도 PROCESSING 세션과 초안 사본을 정리한다.

운영 로그·실제 AI 호출·운영 DB 변경 없이 인메모리 저장소와 기존 실행기 상태 초기화로
검증한다. Studio Dockerfile의 기존 base·ai·audio 의존성을 사용한다.

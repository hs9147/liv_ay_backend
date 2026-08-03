# 운영 체크리스트 (백엔드)

배포 전후로 확인할 항목과, 운영 중 추적해야 할 리스크를 모아 둔다.
코드가 바뀌면 이 문서의 "응답 후 실행 경로" 표도 함께 갱신한다.

---

## 1. 배포 체크리스트

### 배포 단위가 둘이다

| 서비스 | 이미지 | 진입점 | 배포 방법 |
|---|---|---|---|
| `liv-ay-backend` | `Dockerfile` | `app.main:app` | `cloudbuild.yaml` (빌드→푸시→배포 자동) |
| `liv-ay-studio-api` | `Dockerfile.studio` | `app.entrypoints.studio_api:app` | `./deploy-studio.sh` (**수동**) |

- [ ] **`cloudbuild.yaml`은 studio-api를 배포하지 않는다.** studio 코드나 studio가 의존하는 shared/content 코드가 바뀌었으면 `./deploy-studio.sh`를 반드시 함께 돌린다.
- [ ] 두 배포 단위가 서로 다른 라우터를 마운트한다. **조립 지점(entrypoints)에서만 연결되는 의존성**은 한쪽에서만 깨질 수 있다 (예: `app/shared/content_publishing.py` 포트는 `studio_api.py`가 등록한다). 새 포트를 추가하면 두 entrypoint 모두 확인.
- [ ] 앱(프론트) 릴리스보다 **백엔드를 먼저** 배포한다. 미션 UI 등 신규 화면은 백엔드 응답이 없으면 빈 상태로 뜬다.

### 배포 전 로컬 확인

```bash
lint-imports          # 도메인 경계 계약 (3 kept, 0 broken)
pytest                # 전체 테스트
```

- [ ] 두 컨테이너 기동 시뮬레이션 (조립 누락은 테스트로 안 잡히는 경우가 있다)

```bash
env GCP_PROJECT_ID=x GCS_BUCKET_NAME=x APP_ENV=development JWT_SECRET=x python3 -c "
import app.main, app.entrypoints.studio_api
import app.shared.content_publishing as p
print('studio 포트 등록:', p._creator is not None)"
```

### 배포 후

- [ ] `curl $URL/health`
- [ ] Cloud Logging에서 기동 로그 확인 (`severity>=ERROR` 없는지)
- [ ] 아래 3절 모니터링 쿼리로 지연·오류 확인

---

## 2. min-instances=0 — 응답 후 실행 경로 리스크 ⚠️

**현재 운영은 `min-instances=0`이다.** 트래픽이 없으면 인스턴스가 종료된다.

두 가지를 구분해야 한다:

| 방식 | 요청 수명 | scale-to-zero 시 |
|---|---|---|
| FastAPI `BackgroundTasks.add_task` | ASGI 요청 사이클 **안**에서 실행 | 비교적 안전. 단 `--timeout=60s` 예산을 함께 쓴다 |
| `asyncio.create_task` (분리) | 요청 밖으로 **탈출** | **인스턴스 종료 시 소실** |

그리고 **종료 시 분리 태스크를 드레인하지 않는다** — `app_api.py`의 lifespan은 로그만 남긴다. SIGTERM(스케일 다운, 리비전 교체)이 오면 진행 중이던 분리 태스크는 그대로 사라진다.

### 분리 태스크(`create_task`) — 소실 위험 높음

| 위치 | 하는 일 | 소실 시 영향 | 완화 |
|---|---|---|---|
| `party_service` `_BG_TASKS` (async 턴·동기 턴) | AI 씬 생성 + 코인 차감 + 커밋 | **턴이 진행되지 않음** | `submit_action`의 120초 stuck 복구 (다음 요청 필요) |
| `game_service` `_run_in_background(_bookkeeping)` | 정산(**금전**)·사용량 카운터·플레이 통계·플레이 미션 진행도 | 정산 누락, 한도 카운터 미증가 | 없음 |
| `multi.py` `_spawn_moderation_review` | 채팅 모더레이션 | 유해 메시지 미검열 | 없음 |
| `content_stream` `_run()` | 추출/에피소드 생성 | SSE가 열려 있는 동안은 요청이 살아 있음. 클라이언트 이탈 시 위험 | — |

### `BackgroundTasks` — 상대적으로 안전

`auth.py`의 **이메일 인증 코드 발송**(`svc.send_email`), 콘텐츠 본문 모더레이션, RAG 인덱싱(`content.py`·`graph_nodes.py`), 크리에이터 등급 승급, 튜토리얼 미션 기록 등.

- [ ] **추적**: `--no-cpu-throttling` 적용 여부 결정 (미적용 상태)
  - 적용 시: 분리 태스크가 확실히 완료됨. 인스턴스 기반 과금으로 전환
  - 미적용 유지 시: 위 표의 "완화" 열이 유일한 방어. 정산 누락은 방어 수단이 없음
- [ ] **추적**: lifespan shutdown에서 `_BG_TASKS` 드레인 추가 검토 (리비전 교체 시 소실 방지)
- [ ] **추적**: 정산(`distribute_revenue`)을 응답 경로로 되돌리거나 재시도 가능한 큐로 옮길지 검토

---

## 3. 모니터링

로그는 JSON 한 줄 구조화(`app/core/observability.py`)라 필드로 바로 쿼리된다.

```
# 턴 구간별 소요 — 성능 판단 근거
resource.labels.service_name="liv-ay-backend"
jsonPayload.totalMs > 0
# 필드: jsonPayload.phaseMs.{prepare,rag,ai,stage,commit}, jsonPayload.turnMode

# AI가 지배적인지 (2단계 최적화 판단)
jsonPayload.phaseMs.ai > 3000

# 느린 요청
jsonPayload.durationMs > 5000

# 특정 요청 추적 (앱이 보낸 X-Request-Id를 그대로 이어받는다)
jsonPayload.requestId="<id>"

# 백그라운드 소실 징후
jsonPayload.message=~"Stuck processing detected"
jsonPayload.message=~"CREDIT REFUND FAILED"
jsonPayload.message=~"Turn bookkeeping failed"
```

- [ ] **추적**: `phaseMs` 수집 후 성능 2단계 결정
  - `ai`가 지배적 → SSE 스트리밍 / Gemini context caching
  - `prepare`·`commit` 비중 유의미 → 세션 문서 쓰기 병합, Firestore 비동기화

---

## 4. 알려진 제약 / 부채

- **Cloud Run `--timeout=60s`** — 싱글 턴은 AI 생성을 요청 안에서 처리한다. 긴 생성은 여기 걸릴 수 있다(멀티가 백그라운드로 도는 이유).
- **잔액 부족 시 AI 비용** — 코인 차감 확정이 AI 호출 뒤로 갔다. 프론트가 로컬 잔액으로 사전 차단하지만 **서버 측 사전 방어는 없다.** 악의적 클라이언트가 AI 비용을 유발할 수 있다.
- **배포 단위별 조립 차이를 테스트가 구조적으로 못 잡는다** — 테스트는 한 프로세스에서 돈다. shared 포트가 늘면 `tests/test_content_publishing_port.py`처럼 배포 단위 기준 테스트를 함께 추가할 것.
- **`apply_coin`/`apply_gem`이 동기 Firestore 트랜잭션** — `async` 안에서 호출되어 이벤트 루프를 막는다(코드베이스 전반 패턴).
- **`.importlinter` 동결 목록** — 남은 항목은 후속 해소 대상. 목록에 새 항목을 추가하는 PR은 원칙적으로 거부한다.

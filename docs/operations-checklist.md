# 운영 체크리스트 (백엔드)

배포 전후로 확인할 항목과, 운영 중 추적해야 할 리스크를 모아 둔다.
코드가 바뀌면 이 문서의 "응답 후 실행 경로" 표도 함께 갱신한다.

---

## 1. 배포 체크리스트

### 배포 단위가 다섯이다

| 서비스 | 이미지 | 진입점 | 배포 방법 |
|---|---|---|---|
| `liv-ay-backend` | `Dockerfile` | `app.main:app` | `cloudbuild.yaml` (빌드→푸시→배포 자동) |
| `liv-ay-studio-api` | `Dockerfile.studio` | `app.entrypoints.studio_api:app` | `./deploy-studio.sh` (**수동**) |
| `liv-ay-media-api` | `Dockerfile.media` | `app.entrypoints.media_api:app` | `./deploy-media.sh` (**수동**) |
| `liv-ay-universe-api` | `Dockerfile.universe` | `app.entrypoints.universe_api:app` | `./deploy-universe.sh` (**수동**) |
| `liv-ay-world-api` | `Dockerfile.world` | `app.entrypoints.world_api:app` | `./deploy-world.sh` (**수동**) |

- [ ] **`cloudbuild.yaml`은 app-api만 배포한다.** studio·media·universe·world 코드나 그것들이 의존하는 shared 코드가 바뀌었으면 해당 `./deploy-*.sh`를 반드시 함께 돌린다. **자동 배포가 끝났다는 것과 그 변경이 올라갔다는 것은 다른 말이다.**
- [ ] 다섯 배포 단위가 서로 다른 라우터를 마운트한다. **조립 지점(entrypoints)에서만 연결되는 의존성**은 한쪽에서만 깨질 수 있다 (예: `app/shared/content_publishing.py` 포트는 `studio_api.py`가 등록한다). 새 포트를 추가하면 다섯 entrypoint 모두 확인.
- [ ] **media-api는 프론트가 직접 부른다.** 앱은 `MEDIA_API_BASE_URL`(frontend `.env`)로 이쪽에 붙는다 — app-api를 배포해도 미디어 경로는 바뀌지 않는다. 반대로 프로바이더 교체처럼 media만 바뀐 변경에 `cloudbuild.yaml`을 기다리면 아무 일도 일어나지 않는다.
- [ ] 단위가 또 늘면 이미지·배포 스크립트가 같이 생겨야 한다 — `tests/test_deployment_artifacts.py`가 지킨다(entrypoint만 늘면 실패한다). world-api가 실제로 스크립트 없이 만들어졌다.
- [ ] 앱(프론트) 릴리스보다 **백엔드를 먼저** 배포한다. 미션 UI 등 신규 화면은 백엔드 응답이 없으면 빈 상태로 뜬다.

### 세계 하역 (liv_ay_world K-11)

- [ ] **서버는 고르기만 한다.** `GET /api/v1/world/maintenance/unload-candidates`(관리자 게이트)가 내려도 되는 세계를 유휴가 긴 순서로 준다. 스냅샷을 들고 있는 쪽이 런타임이므로 **실제 하역은 클라이언트가 하고** `POST /world/worlds/{worldId}/unload`로 보고한다.
- [ ] **상한은 이 API가 정하지 않는다.** K-11 실측이 월드당 **529KB**이므로 "몇 개까지 살릴 수 있는가"는 런타임 가용 메모리를 아는 쪽의 계산이다(예: 512MB 여유 → 900개 남짓). 정해지면 목록 앞에서부터 필요한 만큼 자른다.
- [ ] 재실자가 있는 세계는 후보에 오르지 않는다 — 안에 있는 비아토레가 함께 사라진다. `unload`도 같은 검사를 하므로 이중이다.
- [ ] **낡은 재실 기록은 무시한다.** 강제 종료된 클라이언트는 퇴장 신고를 못 하고, 그 기록을 그대로 믿으면 아무도 없는 세계가 영원히 하역되지 않는다. 유휴 문턱과 같은 잣대를 쓴다 — 그만큼 조용했다면 안에 있다고 볼 근거도 함께 사라진다.
- [ ] 보고가 한 번도 없던 세계는 후보가 아니다. 런타임이 들고 있지 않다는 뜻이므로 내릴 것이 없다.
- [ ] **계보의 잎부터 내려간다.** 살아 있는 자식이 있는 세계는 후보가 아니다 — 자식이 부모의 `CommandEnvelope`를 공유하므로 부모를 먼저 내려도 메모리가 돌아오지 않는다. 잎이 내려가면 다음 회차에 부모가 잎이 된다.

### 배포 전 로컬 확인

```bash
lint-imports          # 도메인 경계 계약 (3 kept, 0 broken)
pytest                # 전체 테스트
```

- [ ] 다섯 컨테이너 기동 시뮬레이션 (조립 누락은 테스트로 안 잡히는 경우가 있다)

```bash
env GCP_PROJECT_ID=x GCS_BUCKET_NAME=x APP_ENV=development JWT_SECRET=x python3 -c "
import app.main, app.entrypoints.studio_api, app.entrypoints.media_api, app.entrypoints.universe_api, app.entrypoints.world_api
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

# 멀티만 (partyMode로 경로 구분: async / sync / solo)
jsonPayload.turnMode="multi"
jsonPayload.partyMode="sync"

# RAG 경로 구분 — 벡터 검색은 자유 플레이에서만 돈다
jsonPayload.ragMode="vector"     # 자유 플레이 비중 + 벡터 검색 실측
jsonPayload.vectorStore="postgres"   # supabase / postgres / unavailable
jsonPayload.vectorStore="unavailable"  # DSN은 있는데 풀이 없음 = 검색 비활성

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

### `phaseMs` 구간 이름

경로마다 키가 다르다. `totalMs`는 어느 경로든 턴 전체이므로 비교 가능하고,
구간 합은 `totalMs`와 일치한다(마지막 마크 이후 꼬리만 빠진다).

| 경로 | `turnMode` / `partyMode` | 구간 |
|---|---|---|
| 싱글 | `single` | `ban_session` `content` `limit` `session_event` `moderation` `rag` `ai` `stage` `commit` |
| 멀티 실시간 | `multi` / `async` | `prepare` `generate` `commit` |
| 멀티 동기 | `multi` / `sync` | `prepare` `generate` `commit` (+`partyCount`) |
| 멀티 솔로 | `multi` / `solo` | `prepare` `rag` `ai` `commit` |

싱글의 앞 5개는 예전 `prepare` 한 덩어리를 쪼갠 것이다. `session_event`·`moderation`은
조건부 실행이라 안 돌면 0ms로 찍힌다(0이 곧 "안 돌았다"는 근거).
`ban_session`은 제재 확인용 `users`와 세션 문서를 동시에 읽는 구간이다.

멀티 `generate`는 `_generate_party_scene` 전체(RAG+AI+표시 씬 구성)다. 동기 모드는
파티 수만큼 동시 호출하므로 `partyCount`와 함께 읽어야 한다.

**`ragMode`는 네 로그 모두에 붙는다.** `event`면 Firestore 이벤트 기반 조회,
`vector`면 임베딩+벡터 검색이고 이때만 `vectorStore`가 함께 나온다. 이 판별자
없이 `phaseMs.rag`를 집계하면 성격이 다른 두 경로가 한 숫자로 섞인다.

- [ ] **추적**: `phaseMs` 수집 후 성능 2단계 결정 → 측정값과 판단 항목은 **4.5절**에 모아 둔다
  - `ai`가 지배적 → SSE 스트리밍 / Gemini context caching
  - `commit` 비중 유의미 → 세션 문서 쓰기 병합
  - 싱글 앞 6구간 합이 유의미 → 독립 조회 병렬화 + Firestore 비동기화

---

## 4. 출시 전 검증 항목 (구현 상태 · 성능)

아래는 코드로 확인한 현재 상태다. **Mock/미검증으로 남아 있는 항목이 있으니 출시 전 반드시 확인**한다.

### 4.1 별점 — 구현됨

- 저장: `content_service.rate_content` (Firestore 트랜잭션으로 `rating_count`/평균 갱신)
- 노출: 목록·상세 응답의 `rating_count`, 게임 종료 시 `should_show_rating`
- 크리에이터 등급 승격 조건에 사용 (`PRO_CREATOR_CONDITIONS`: `rating_count 15`, `avg_rating 3.5`)

중복 평가는 `ratings/{content_id}/reviews/{uid}` 문서 존재로 막는다(`ALREADY_RATED_CONTENT`).
평가는 `ratings_enabled`가 켜진 콘텐츠에만 허용된다.

- [ ] **중복 방지에 경합 구멍이 있다** — 존재 확인과 `set()`이 트랜잭션 밖이라, 동시 요청 시 두 번 기록되고 `rating_count`가 2 오를 수 있다. 평균 왜곡 리스크가 문제되면 리뷰 문서 생성을 트랜잭션 안으로 옮길 것
- [ ] 평가 수정/삭제 경로가 없다 — 제품상 의도된 것인지 확인
- [ ] 등급 승격 임계값(`rating_count 15`, `avg_rating 3.5`)이 실제 운영 데이터 기준으로 타당한지

### 4.2 전화 인증 / 성인 인증 — ⚠️ 본인확인 제공사 미계약 (현재 차단 상태)

**전화 인증은 실제 검증이다.** Firebase Phone Auth로 앱에서 OTP를 마치고 토큰 claim의 `phone_number`를 서버가 읽는다(`/auth/phone-verify`). 서버가 번호를 신뢰해도 되는 구조.

**성인 인증은 자가 신고 구멍을 막고 fail closed로 전환했다.** 다만 제공사 연동 전까지는 **성인 인증 자체가 불가능하다**(의도된 상태).

| 엔드포인트 | 상태 |
|---|---|
| `POST /auth/adult-verify/start` | 제공사 미등록이면 501. 등록 시 제공사가 발급한 URL 반환 |
| `POST /auth/adult-verify` | `verification_id`+`method` 필수. 세션 소유자 대조 후 **제공사에 생년월일을 되물어 서버가 나이를 판정**한다 |
| `POST /auth/adult-verify/callback` | 제공사 서명 검증(원문 기준). 실패 시 401. **콜백은 플래그를 세우지 않는다** |

핵심 설계:
- 클라이언트가 보낸 값은 어느 것도 인증 성공의 근거가 되지 않는다
- 콜백은 "결과가 나왔다"는 신호일 뿐, 확정은 서버가 제공사에 되물어 한다 — 콜백 위조가 곧 통과가 되지 않도록
- 나이는 제공사의 "성인이다" 값이 아니라 **생년월일로 서버가 계산**한다(연 나이 기준 만 19세). 판정 결과가 아니라 근거(`adult_birth_date`)를 저장해 나중에 재계산할 수 있다
- 세션은 1회용(`consumed`) — 같은 인증 결과를 재사용할 수 없다

- [ ] **본인확인 제공사 계약 후 `app/shared/adult_verification.py`의 `AdultVerificationProvider`를 구현해 `register_provider`로 등록.** 등록 전까지 성인 콘텐츠는 아무도 볼 수 없다(fail closed)
  - 구현할 것: `start()` 인증 URL 발급 / `fetch_result()` 생년월일 조회 / `verify_callback_signature()` 서명 검증
  - 등록 위치는 entrypoint(`app_api.py`) — 포트 등록을 import 부수효과로 두면 배포 단위에 따라 누락된다(1절 참고)
- [ ] 프론트의 제공사 화면 복귀 처리는 제공사별로 다르다(리다이렉트 파라미터 / JS 브리지 / 폴링). 현재는 외부 브라우저로 열고 돌아오면 확정 호출만 한다 — 계약 후 실제 복귀 방식에 맞춰야 한다
- [ ] `firestore.rules`의 `is_adult_verified` 게이트는 이 플래그를 신뢰한다. `users/{uid}`는 클라이언트 쓰기가 전면 차단(Admin SDK만)이므로, 서버 경로만 막으면 플래그 신뢰성이 확보된다
- [ ] 중복 인증 방지: `adult_identity_key`(CI/DI)를 저장하지만 **아직 중복 검사는 하지 않는다**. 한 사람이 여러 계정을 성인 인증할 수 있다

### 4.3 안드로이드 상품 등록 / 인앱결제 — ⚠️ 검증은 구현됨, 시크릿 등록 필요

상품 카탈로그는 `app/models/settlement.py`의 `PRODUCTS`/`PRODUCT_MAP`에 코드로 정의돼 있다. 중복 결제는 `order_id` 멱등 락으로 막는다.

**영수증 검증이 실제로 동작한다**(이전에는 운영에서도 Mock이라 임의 문자열로 무료 획득이 가능했다).

| 스토어 | 검증 |
|---|---|
| Google Play 소비형 | `purchases.products.get` — `purchaseState==0`만 통과. `productId`가 URL에 들어가 다른 상품 토큰은 404 |
| Google Play 구독 | `purchases.subscriptionsv2.get` — ACTIVE/IN_GRACE_PERIOD만 통과. **URL에 productId가 없어 `lineItems`로 직접 대조**한다 |
| App Store | JWS `x5c` 체인을 Apple Root CA에 고정 → leaf 공개키로 서명 검증 → `bundleId` 대조 → Server API v2로 트랜잭션 재확인 |

`orderId`/`transactionId`가 멱등 락의 키다. 응답에 없으면 재생 공격을 막을 수 없으므로 거부한다.

**미설정은 통과가 아니라 거부다.** 시크릿이 빠지면 `PURCHASE_VERIFICATION_UNAVAILABLE`로 결제가 실패한다.

- [ ] **`APPLE_ROOT_CERT_PATH`가 배포 설정에 없다.** 컨테이너에 Apple Root CA - G3 인증서를 넣고 경로를 지정해야 App Store 결제가 열린다 (https://www.apple.com/certificateauthority/)
- [ ] Play Console에 `PRODUCTS`의 `product_id`가 동일하게 등록됐는지 대조
- [ ] `ANDROID_PACKAGE_NAME` 시크릿이 실제 패키지명과 일치하는지
- [ ] 서비스계정에 Play Console "재무 데이터 보기" 권한이 있는지 (없으면 401/403)
- [ ] **`IAP_MOCK_RECEIPTS`를 운영에 절대 켜지 말 것.** `APP_ENV=production`이면 값과 무관하게 무시되지만, 두 겹으로 막는 게 안전하다
- [ ] 샌드박스 결제로 각 스토어 1회씩 실거래 확인 (Apple은 프로덕션 404 → 샌드박스 재조회로 자동 폴백한다)

### 4.4 유해어 필터링 / 개인정보 — 필터는 넓게 적용, 정책 확인 필요

**유해어 필터(`app/shared/moderation_service.py`) 적용 지점** — 닉네임·방/파티 이름, 콘텐츠 제목·시놉시스·본문, 게임 커스텀 입력, 멀티 채팅, 커스텀 캐릭터명, 이미지 생성 프롬프트.

정책: **기본 fail-open**(판정 실패 시 통과). 성인 콘텐츠 등 fail-closed가 필요한 표면은 호출부가 `result.error`로 직접 차단한다.

- [ ] fail-open이 허용되는 표면과 아닌 표면이 의도대로 갈리는지 재확인 (특히 성인 콘텐츠 등록 경로)
- [ ] 모더레이션 타임아웃(`MODERATION_TIMEOUT_SECONDS`) 초과 시 통과되는 것이 운영상 수용 가능한지
- [ ] 채팅 모더레이션은 분리 태스크라 scale-to-zero 시 소실될 수 있다 (2절 참고)

**개인정보**

- `firestore.rules`: `users/{uid}`는 **본인만 읽기, 쓰기 전면 차단**(Admin SDK만). 적절함
- 보관 항목: `phone_number`, `device_id`, `signup_ip`(어비징 탐지용), `email`
- 로그: 현재 `phone_number`/`signup_ip`/`device_id`를 로그에 남기는 지점은 **없다**(확인 완료). 구조화 로그는 `uid`만 남긴다

- [ ] 탈퇴(`request_withdraw`) 시 개인정보 파기 범위와 보관 기간이 방침과 일치하는지
- [ ] `signup_ip`·`device_id` 보관 기간 정책 수립 (어비징 탐지 목적 대비 보관 기간이 과한지)
- [ ] 회귀 점검 — 새 로그 추가 시 PII가 섞이지 않는지
  `grep -rn "phone_number\|signup_ip\|device_id" app/ --include=*.py | grep "logger\."`
- [ ] 개인정보처리방침 고지 항목과 실제 수집 항목 대조

### 4.5 성능 — ⚠️ 싱글만 측정됨, 멀티·콜드 스타트 미측정

측정 기준: 2026-08-03, 리비전 `liv-ay-backend-00169-k2x`, **싱글 턴 15건**
(한 세션·한 유저·한 인스턴스·3분 구간). 쿼리는 3절 참고.

| 구간 | p50 | p50 비중 | 비고 |
|---|---:|---:|---|
| `ai` | 4887ms | **70%** | 최대 11141ms (Gemini 꼬리) |
| `prepare` (현재 6구간으로 분리됨) | 1351ms | **19%** | Firestore 왕복 ~7회, 대부분 순차 |
| `commit` | 226ms | 3% | |
| `stage` | 209ms | 3% | 사건 진행 턴은 1300~1556ms |
| `rag` | 183ms | 3% | 편차 ±3ms |
| **`totalMs`** | **6989ms** | 100% | 최대 13092ms |

**이 수치는 최선 조건이다.** 콜드 스타트·동시 부하·멀티가 전부 빠져 있다.
표본이 15건이라 위 "최대"를 p95로 읽으면 안 된다.

- [ ] **멀티 3경로 실측** — sync·solo·async 각각 한 턴 이상 돌린 뒤
      `jsonPayload.turnMode="multi"`로 로그가 잡히는지 확인.
      잡히지 않으면 남은 가설은 min-instances=0 CPU 스로틀링이다(2절).
      멀티는 전 경로가 `create_task`로 응답 반환 후에 돌기 때문에,
      로그 부재는 곧 **턴 자체가 소실됐다는 신호**일 수 있다
      (`Stuck processing detected` 동반 여부로 구분)
- [ ] **콜드 스타트 실측** — 15분 이상 유휴 후 첫 턴.
      `labels.instanceId`가 바뀐 요청의 `jsonPayload.durationMs`를 본다
- [ ] **동시 부하 실측** — 동시 턴에서 p95가 얼마나 밀리는지.
      동기 모드는 한 턴에 `partyCount`만큼 AI를 동시 호출한다
- [ ] **Log Analytics 업그레이드 여부 확인** — `_Default` 버킷.
      켜지 않으면 분위수 집계가 불가하고, **켜기 이전 로그는 소급 조회되지 않는다**.
      성능 데이터를 모을 계획이면 출시 전에 켜 둘 것
- [ ] **`--timeout=60s` 여유 확인** — 관측 최대가 13.1초(그중 `ai` 11.1초)다.
      싱글은 AI를 요청 안에서 돌리므로 AI 꼬리가 길어지면 요청이 그대로 죽는다.
      `jsonPayload.durationMs > 30000` 이 잡히는지 주기적으로 확인
- [ ] **목표치 합의** — p50/p95 허용선을 정한다. 현재 p50 7초가
      출시 가능한 수준인지는 기술 판단이 아니라 제품 판단이다
- [ ] **개선 착수 여부 결정** — 후보 두 갈래
  - SSE 스트리밍: 총 시간은 그대로, **체감 7초 → 1~2초**. 효과는 크지만
    min-instances=0 + 60초 타임아웃과 얽혀 별도 검토 필요
  - `prepare` 병렬화(독립 조회 동시 실행 + `to_thread`): 총 -0.6~0.7초(~10%).
    확실하지만 폭이 작다. 세분화된 6구간 데이터를 보고 대상을 고른다

---

## 4.6 벡터 저장소 Postgres 전환 (RAG) — ⚠️ VPC 이그레스 미설정

`scene_embeddings`(자유 플레이 RAG)를 Supabase 대신 Postgres로 직접 붙일 수 있다.
`POSTGRES_DSN`이 있으면 asyncpg, 없으면 기존 Supabase 클라이언트를 쓴다.
Supabase도 직접 접속 DSN을 주므로 **두 대상이 같은 코드로 동작**한다.

- [ ] **Cloud Run에 VPC 이그레스가 설정돼 있지 않다.** 외부 IP 없는 VM의 내부 IP는
      지금 상태로 도달 불가다. `cloudbuild.yaml`·`deploy.sh`에 아래 중
      하나를 추가해야 한다 (VPC/서브넷 이름은 실제 값으로):
  ```
  # Direct VPC egress (권장 — 커넥터 불필요, 비용 낮음)
  --network=<VPC> --subnet=<SUBNET> --vpc-egress=private-ranges-only
  # 또는 Serverless VPC Access 커넥터
  --vpc-connector=<CONNECTOR> --vpc-egress=private-ranges-only
  ```
  설정 없이 DSN만 넣으면 연결이 매달린다. 그래서 풀 생성 timeout을 5초로 두어
  조용한 지연이 아니라 기동 로그의 오류로 드러나게 했다.
- [ ] VM에 `supabase_migrations/001~003`을 순서대로 적용 (pgvector 확장 포함).
      `match_scene_embeddings` 함수는 만들지 않아도 된다 — asyncpg 경로는 함수 대신
      쿼리를 직접 쓴다
- [ ] 방화벽에서 서브넷 → VM:5432 허용
- [ ] 전환 후 임베딩 재인덱싱. 기존 Supabase 데이터는 옮겨지지 않는다
- [ ] **`studio_scene_nodes`·`studio_rag`는 아직 Supabase에 남는다.** `node_graph_service`가
      동기 메서드로 그 테이블을 쓰는데 asyncpg는 async 전용이라, 그쪽을 async로
      바꾸는 것이 선행돼야 한다. 테이블 단위로 통째로 옮겨야 데이터가 갈리지 않는다
- [ ] **성능 비교는 배포 후 데이터로 한다.** 첫 수집분(`phaseMs.rag` p50 183ms)은
      전부 이벤트 기반 경로(Firestore)였다 — 벡터 검색은 `free_play`에서만 돈다.
      이제 `ragMode`/`vectorStore`가 붙으므로 아래 순서로 비교한다:
  1. 현행(Supabase)에서 `ragMode="vector"` 수집 — 자유 플레이 비중과 지연 확인
  2. `POSTGRES_DSN` 적용 후 같은 쿼리로 `vectorStore="postgres"` 수집
  3. 두 집합의 `phaseMs.rag` p50/p95 비교
  - 자유 플레이 비중이 낮으면 전체 턴 평균 영향은 작다. 비중부터 보고 판단할 것

---

## 5. 알려진 제약 / 부채

- **Cloud Run `--timeout=60s`** — 싱글 턴은 AI 생성을 요청 안에서 처리한다. 긴 생성은 여기 걸릴 수 있다(멀티가 백그라운드로 도는 이유).
- **서버 일일 예산 캡이 하드 컷이 아니다** — 턴 경로(`check_limit`)는 Firestore를 읽지 않고 프로세스 안 플래그(`_budget_blocked`)만 본다. 플래그는 비용 누적(`_add_server_cost`, 백그라운드)이 갱신한다. 사용자 요청을 예산 조회로 막지 않겠다는 결정이고, 대가는 **인스턴스마다 한 턴 늦게 안다**는 것이다(`max-instances=10`이면 최대 그만큼 초과 가능). 원래도 `_check_server_budget`이 Firestore 오류를 삼키고 통과시키는 fail-open이었다.
  - 이미지/비디오/BGM 생성은 `check_and_increment` 경로라 예산을 여전히 동기로 확인한다 — 건당 비용이 큰 작업이라 그대로 뒀다.
- **잔액 부족 시 AI 비용** — 코인 차감 확정이 AI 호출 뒤로 갔다. 프론트가 로컬 잔액으로 사전 차단하지만 **서버 측 사전 방어는 없다.** 악의적 클라이언트가 AI 비용을 유발할 수 있다.
- **배포 단위별 조립 차이를 테스트가 구조적으로 못 잡는다** — 테스트는 한 프로세스에서 돈다. shared 포트가 늘면 `tests/test_content_publishing_port.py`처럼 배포 단위 기준 테스트를 함께 추가할 것.
- **`apply_coin`/`apply_gem`이 동기 Firestore 트랜잭션** — `async` 안에서 호출되어 이벤트 루프를 막는다(코드베이스 전반 패턴).
- **`.importlinter` 동결 목록** — 남은 항목은 후속 해소 대상. 목록에 새 항목을 추가하는 PR은 원칙적으로 거부한다.

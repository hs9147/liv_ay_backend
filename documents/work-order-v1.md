# Liv-ay 런칭 준비 업무지시서 (v1.0)

> **작성:** 프로젝트 책임자 코드 리뷰 결과 기반 (2026-05-05)
> **대상 레포:** `hs9147/liv_ay_backend` · `hs9147/liv_ay_frontend`
> **개발 브랜치:** `claude/implementation-guidelines-3MFiw` (양 레포 동일)
> **우선순위 정책:** 런칭 차단 이슈를 P0로 먼저 해결 → P1 보강 → P2 후속 과제로 분리

---

## Context — 왜 이 지시서가 필요한가

`liv-ay-final-architecture.md`에 정의된 "100% 서버 통제 / Firestore 읽기 전용" 아키텍처가
양 레포에 대부분 구현되어 있고 코드 품질도 양호하다. 다만 전체 코드 리뷰 결과
**프로덕션 배포 시 결제·관리자 기능이 즉시 깨지는 결함**과 **환경 설정이 개발용으로 남아 있는
런칭 차단 항목**이 다수 발견되었다. 이 지시서는 그 항목들을 우선 정리해 런칭 가능 상태에
도달시키고, 후속 과제를 분리하여 일정 압박 없이 처리하기 위한 것이다.

---

## 0. 결함 요약 (Severity 기준)

| #  | 영역 | Severity | 증상 |
|----|------|----------|------|
| F1 | 백엔드 | P0 | `app/main.py`에 `admin.router`가 import만 되고 `include_router` 누락 → 어드민 API 전체 404 |
| F2 | 프론트 | P0 | `purchase_manager.dart`가 store 값으로 `apple_store` 전송하나 백엔드는 `app_store`만 인식 → **iOS 결제 100% 실패** |
| F3 | 백엔드 | P0 | `CORSMiddleware` `allow_origins=["*"]` + `allow_credentials=True` 조합은 브라우저에서 무효 (웹 빌드 차단) |
| F4 | 프론트 | P0 | `api_client.dart` baseUrl이 `https://api.liv-ay.com`로 하드코딩 — 실제 Cloud Run 도메인으로 교체 필요 |
| F5 | 프론트 | P0 | Firebase 운영 키 파일(`google-services.json` / `GoogleService-Info.plist`) 미반영 |
| F6 | 프론트 | P0 | AdMob 광고 단위 ID, IAP 상품 ID가 테스트/예시값 — 운영 콘솔 등록값으로 교체 필요 |
| F7 | 프론트 | P1 | `purchase_manager.dart`가 결제 결과를 `print`로만 출력 → 사용자 피드백 부재 |
| F8 | 프론트 | P1 | `apiClient.post('/credit/purchase', …)` 등 raw `_dio.post` 사용 경로는 인터셉터의 `ApiException` 매핑은 받지만 402/429 분기 처리 누락 |
| F9 | 백엔드 | P1 | 커밋된 `.DS_Store` (`/`, `app/`, `app/routes/`, `app/models/`) — `.gitignore` 적용 후 정리 |
| F10 | 백엔드 | P2 | `_verify_google_play` / `_verify_app_store` TODO — Mock 유지 (사용자 결정), 후속 과제로 분리 |
| F11 | 백엔드 | P2 | `test_api.py` 단일 스크립트 외 단위/통합 테스트 부재 |
| F12 | 백엔드 | P2 | 일일 예산 5만원 도달 시 알림 채널 없음 (현재는 차단만) |

---

## 1. 백엔드 업무지시 (`liv_ay_backend`)

> **개발 브랜치:** `claude/implementation-guidelines-3MFiw`
> **검증:** `pytest test_api.py` 통과 + `uvicorn app.main:app --reload`로 `/docs` 라우트 카운트 확인

### B-P0-1. 어드민 라우터 등록 누락 수정 [F1]
**파일:** `app/main.py`

`from app.routes import auth, content, game, image, credit, admin` 까지는 정상이지만
`app.include_router(...)` 블록에 admin이 빠져 있다. 다음 한 줄 추가:

```python
app.include_router(admin.router, prefix="/api/v1")
```

**확인:** 서버 기동 후 `GET /api/v1/admin/budget` (관리자 토큰)에 200/401/403이 떨어져야 한다 (현재는 404).

### B-P0-2. CORS 정책 운영 모드 분리 [F3]
**파일:** `app/main.py`, `app/core/config.py`

- `allow_origins=["*"]`은 `allow_credentials=True`와 함께 쓸 수 없다. 운영에서는 `settings.origins_list`를 사용하도록 전환.
- `config.py`의 `allowed_origins` 기본값을 운영 도메인 (예: `https://liv-ay.com,https://www.liv-ay.com`)으로 환경변수 기반 주입.
- 개발 환경에선 `ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8000`처럼 명시.

### B-P0-3. macOS 메타파일 정리 [F9]
**파일:** `.DS_Store`, `app/.DS_Store`, `app/routes/.DS_Store`, `app/models/.DS_Store`

- `.gitignore`에 `**/.DS_Store`가 이미 포함되어 있는지 확인 후 추가.
- `git rm --cached`로 트래킹 해제 후 커밋.

### B-P1-1. store 식별자 정합성 점검 [F2와 한 쌍]
**파일:** `app/services/purchase_service.py`

- 현재 `process_purchase`는 `store == "google_play"` / `store == "app_store"`만 인식하고 그 외는 `ValueError("Unknown store: ...")` 처리.
- 프론트에서 `app_store`로 통일 전송하도록 수정(F2)될 예정. 이 라인은 변경 불필요하나, 추후 영수증 검증 구현(F10)에서 동일 식별자를 재사용해야 하므로 라우터/서비스 모두 `app_store` 표기를 표준으로 명문화.
- `app/models/settlement.py`의 `PurchaseRequest.store` Literal 타입을 `Literal["google_play", "app_store"]`로 강제.

### B-P2-1. 영수증 검증 후속 과제 분리 [F10]
- `_verify_google_play` / `_verify_app_store`의 TODO는 **별도 백로그 이슈**로 분리. 본 지시서에서는 Mock 유지.
- 후속 이슈에 다음 항목을 명시: Google Play Developer API + 서비스계정 키 시크릿 매니저 등록, App Store Server API JWT 서명, `_is_duplicate_order` 잠금 강화(현재 firestore document exists 체크만 → 트랜잭션화 검토).

### B-P2-2. AI 예산 알림 채널 [F12]
- 현재 `monitor_service._check_server_budget`이 5만원 초과 시 `is_blocked=True`만 설정.
- 후속 과제로 80% 도달 시 Slack/이메일 알림 발송(예: Cloud Functions + Pub/Sub) 설계.

### B-P2-3. 테스트 슈트 보강 [F11]
- `test_api.py` 단일 스크립트를 `tests/` 디렉토리 단위/통합 분리.
- 우선순위: `credit_engine` 트랜잭션, `monitor_service` 한도 체크, `game_service.next_scene` 코인 롤백 경로.

### 참고: 변경하지 말 것 (검토 결과 의도된 설계)
- `dependencies.get_current_user`의 Custom claims 우선 + Firestore fallback: **유지** (Firestore read 절약 의도).
- `auth/phone-verify`의 모호한 에러 메시지: **유지** (어뷰징 정보 차단 의도, `architecture.md` 명시).
- Firestore Rules의 모든 쓰기 차단: **유지** (서버 통제 헌법).

---

## 2. 프론트엔드 업무지시 (`liv_ay_frontend`)

> **개발 브랜치:** `claude/implementation-guidelines-3MFiw`
> **검증:** `flutter analyze` 무경고 + `flutter run`으로 로그인→홈→게임 1턴→상점 결제 모의 흐름 통과

### F-P0-1. 결제 store 식별자 정정 [F2]
**파일:** `lib/services/purchase_manager.dart` (line ~57 부근)

```dart
// before
String store = defaultTargetPlatform == TargetPlatform.iOS ? 'apple_store' : 'google_play';

// after
String store = defaultTargetPlatform == TargetPlatform.iOS ? 'app_store' : 'google_play';
```

**근거:** 백엔드 `purchase_service.py`는 `app_store`만 인식. 프론트의 `apple_store`는 즉시 `ValueError("Unknown store: apple_store")` → 400 반환.
**검증:** iOS 시뮬레이터에서 Mock 영수증으로 `gem_6_5500` 구매 → `gem_balance` 응답 200 확인.

### F-P0-2. API baseUrl 운영 도메인 교체 [F4]
**파일:** `lib/core/api_client.dart` (line ~24)

- 현재: `'https://api.liv-ay.com/api/v1'` (placeholder)
- 실제 Cloud Run 배포 도메인(예: `https://liv-ay-backend-xxxxx-an.a.run.app/api/v1` 또는 커스텀 도메인)으로 교체.
- 빌드 환경 분리를 위해 `--dart-define=API_BASE_URL=...`로 주입받는 구조 권장:
  ```dart
  static const _envBase = String.fromEnvironment('API_BASE_URL');
  ```
  release 빌드 시 `flutter build apk --dart-define=API_BASE_URL=...`.

### F-P0-3. Firebase 운영 키 파일 반영 [F5]
**파일:** `android/app/google-services.json`, `ios/Runner/GoogleService-Info.plist`, `lib/firebase_options.dart`

- 현재 파일은 dev 프로젝트 키 가능성 높음(`firebase_options.dart`는 자동 생성).
- 운영 Firebase 프로젝트 생성 후 `flutterfire configure`로 재생성.
- 키 파일들은 `.gitignore` 처리되어 있는지 확인 (현재 `.gitignore` 점검 필요).

### F-P0-4. AdMob 광고 단위 ID 교체 [F6]
**파일:** `lib/services/ad_manager.dart`

- 테스트 단위 ID(`ca-app-pub-3940256099942544/...`)를 AdMob 콘솔에서 발급받은 운영 ID로 교체.
- 안드로이드 `AndroidManifest.xml`, iOS `Info.plist`의 `GADApplicationIdentifier`도 운영 앱 ID로 교체.
- (현재 `ad_manager.dart`를 직접 읽지는 못함. 작업자는 `replicate.test` 등 잔존 테스트값 일괄 검색 후 교체.)

### F-P0-5. IAP 상품 ID 양 스토어 등록 [F6]
**참조:** 백엔드 `app/models/settlement.py`의 `PRODUCT_MAP`

- Google Play Console / App Store Connect에 다음 ID로 in-app product 등록:
  - `gem_1_1100`, `gem_6_5500`, `gem_30_22000`, `pro_monthly`
- 가격은 백엔드 `price_krw`에 맞춰 등록 (₩1,100 / ₩5,500 / ₩22,000 / ₩29,000).
- 등록 후 sandbox 계정으로 결제 → `/credit/purchase` → `gem_balance` 증가까지 e2e 통과 확인.

### F-P1-1. 결제 결과 사용자 피드백 [F7]
**파일:** `lib/services/purchase_manager.dart`

- 현재 결제 성공/실패가 `print`로만 출력. 다음으로 교체:
  - 성공 시: 전역 `ScaffoldMessenger`로 SnackBar("OO보석이 충전되었습니다") + `userProvider.fetchMe()` 호출하여 잔액 갱신.
  - 검증 실패 시: SnackBar("결제 검증에 실패했습니다. 영수증을 보관해 주세요.").
- `PurchaseManager`가 위젯 트리와 분리되어 있어 `GlobalKey<NavigatorState>` 또는 Riverpod `ProviderContainer`를 통해 메시지 디스패치하는 패턴 채택.

### F-P1-2. raw `_dio.post`/`get` 사용처 정리 [F8]
**파일:** `lib/core/api_client.dart` 마지막의 범용 `get`/`post` 메서드, `purchase_manager.dart`의 `apiClient.post('/credit/purchase', ...)`

- 인터셉터의 `ApiException` 매핑은 작동하지만 호출부에서 try/catch 없이 사용하면 dialog/snackbar 트리거가 누락된다.
- `verifyPurchase(productId, store, receipt)` 같은 전용 메서드(이미 정의됨)를 사용하도록 통일하고, 범용 `post`/`get`은 점진적으로 제거.

### F-P1-3. 광고 끄기(`ad_no_expiry`) 클라이언트 반영
**파일:** `lib/providers/user_provider.dart`, `lib/services/ad_manager.dart`

- `users/{uid}.credits.ad_no_expiry`가 `now` 이후이면 보상형/배너 광고 노출 중단.
- 현재 `userProvider`가 `ad_no_expiry`를 노출하는지 확인 후 미노출 시 `UserState`에 필드 추가.

### F-P1-4. 슬롯 풀 처리 UX
**파일:** `lib/screens/home_screen.dart` `_startGame`

- 백엔드 `/game/start`가 슬롯 3개 차면 409 반환. 현재는 `SnackBar`로만 안내.
- "기존 슬롯 중 어느 것을 지울지" 선택 UI 필요 (`/game/sessions` GET → 다이얼로그 → `DELETE /game/sessions/{contentId}` → start 재시도).

### F-P2-1. 미구현 화면 보강
- 현금화 화면 (`/credit/cashout`): 프로 등급 + 10,000코인 이상 시 진입.
- 구독 가입/관리 (`pro_monthly`).
- 신고 화면 (`/content/{id}/report`).
- 거래 내역 (`/credit/transactions`).

### F-P2-2. 위젯/통합 테스트 보강
- `gameplay_screen`의 Optimistic UI 동작, lifecycle pause/resume 시 stream 일시정지 동작에 대한 widget test 작성.

### 참고: 변경하지 말 것 (검토 결과 의도된 설계)
- `gameplay_screen.dart`의 `WidgetsBindingObserver` + `_sessionSub.pause()` 패턴: **유지** (DB 비용 방어 핵심).
- `api_client.dart` 인터셉터의 `getIdToken()` 캐시 우선 + 401 시에만 `getIdToken(true)` 갱신: **유지** (Firebase 할당량 보호).
- `rating_stars.dart`의 `should_show_rating` 서버 플래그 의존: **유지** (헌법 명시).
- 클라이언트 코인/턴 계산 미수행: **유지** (어뷰징 방어 핵심).

---

## 3. 작업 순서 (양 레포 공통)

1. **P0 일괄 처리 (1일):** B-P0-1/2/3 + F-P0-1/2 — 코드 한 줄~수십 줄 변경. 단독 PR.
2. **운영 자산 교체 (스토어 검수 시작):** F-P0-3/4/5 — Firebase/AdMob/IAP 콘솔 작업, 코드 PR과 별도로 자산 등록 단계 확인.
3. **P1 보강 (3~5일):** F-P1-1/2/3/4, B-P1-1.
4. **P2 백로그화:** B-P2-1/2/3, F-P2-1/2 — 별도 이슈로 등록 후 본 PR과 분리.

---

## 4. 검증 (End-to-End 시나리오)

Cloud Run에 백엔드 배포 + Flutter dev 빌드로 다음 흐름이 모두 성공해야 P0 완료:

1. 신규 가입(Google) → `/auth/register` 200 → 닉네임 다이얼로그 종료.
2. `/auth/daily-coin` POST → `coin_balance` 50, 재호출 시 429.
3. 홈 화면 `featured` 콘텐츠 → 게임 시작 → `/game/start` 200, `gameSessions` Stream 수신.
4. 직접 입력 1회 → `/game/next` 200, `coin_spent: 10`, `coin_balance` 갱신, optimistic scene 표시 후 firestore scene으로 전환.
5. 코인 0 상태에서 직접 입력 → 402 → 상점 다이얼로그 → IAP `gem_6_5500` 구매(sandbox) → `app_store` payload로 `/credit/purchase` 200 → 보석 6 충전 SnackBar.
6. iOS와 Android 빌드 모두 동일 통과.
7. 어드민 계정으로 `/api/v1/admin/budget` 200.

---

## 5. 핵심 파일 인덱스

**백엔드:**
- `app/main.py` (라우터 등록, CORS)
- `app/core/config.py` (환경변수)
- `app/services/purchase_service.py`, `app/models/settlement.py` (결제)
- `app/services/game_service.py`, `app/services/credit_engine.py`, `app/services/monitor_service.py` (헌법 — 변경 금지)
- `app/routes/admin.py` (등록 누락 라우터)

**프론트엔드:**
- `lib/core/api_client.dart` (baseUrl, 인터셉터)
- `lib/services/purchase_manager.dart` (결제 식별자, 사용자 피드백)
- `lib/services/ad_manager.dart` (광고 단위 ID)
- `lib/screens/gameplay_screen.dart`, `lib/widgets/rating_stars.dart` (헌법 — 변경 금지)
- `lib/firebase_options.dart`, `android/app/google-services.json`, `ios/Runner/GoogleService-Info.plist`
- `pubspec.yaml` (버전 +1 검토)

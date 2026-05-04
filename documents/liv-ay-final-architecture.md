# Liv-ay 최종 아키텍처 설계도
> 대상: 프론트엔드(Gemini) 즉시 연동용
> 원칙: 재화/로직 100% 서버 통제 / Firestore 완전 읽기 전용

---

## 1. 전체 구조 한눈에 보기

```
┌─────────────────────────────────────────────────────────┐
│                   Flutter Client                        │
│                                                         │
│  ┌──────────────────────────────────────────────────┐   │
│  │  Firestore SDK (읽기 전용 — Display Only)         │   │
│  │  users/{uid}          → 코인/보석 실시간 표시     │   │
│  │  contents_public      → 홈 목록 실시간 구독       │   │
│  │  gameSessions/{uid}_* → AI 장면 Stream 수신       │   │
│  └──────────────────────────────────────────────────┘   │
│                                                         │
│  ┌──────────────────────────────────────────────────┐   │
│  │  API Client (Dio) — Bearer Token 자동 주입        │   │
│  │  모든 상태 변경은 반드시 API 경유                  │   │
│  │  402 → 상점 팝업 / 429 → 한도 안내               │   │
│  └──────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────┘
           │ HTTPS (Bearer Firebase ID Token)
           ▼
┌─────────────────────────────────────────────────────────┐
│              Cloud Run — FastAPI Backend                │
│                                                         │
│  인증  → Firebase ID Token 검증 (모든 요청)             │
│  재화  → 선차감 후처리, 실패 시 자동 롤백               │
│  AI    → 예산 캡(5만원/일) + 유저 한도 검사 후 호출     │
│  로그  → ai_logs 자동 기록                              │
└─────────────────────────────────────────────────────────┘
           │
     ┌─────┼──────────────────────┐
     ▼     ▼                      ▼
Firestore  Vertex AI          Replicate
(DB)    (게임/평가)           (이미지)
```

---

## 2. Firestore 최종 스키마

### 접근 권한 요약

| 컬렉션 | Flutter 읽기 | Flutter 쓰기 | 용도 |
|--------|------------|------------|------|
| `users/{uid}` | ✅ 본인만 | ❌ | 코인·보석 실시간 표시 |
| `contents_public` | ✅ 전체 | ❌ | 홈 목록, play_count |
| `contents_private` | ❌ | ❌ | AI 프롬프트 (백엔드만) |
| `gameSessions/{uid}_*` | ✅ 본인만 | ❌ | AI 장면 Stream |
| `ratings/{contentId}` | ✅ | ❌ | avg_rating 표시 |
| 그 외 모든 컬렉션 | ❌ | ❌ | API 경유만 |

### 스키마 상세

```
users/{uid}
  ├── uid: string
  ├── nickname: string
  ├── email: string | null
  ├── phone_number: string | null        E.164 형식 (+821012345678)
  ├── device_id: string | null
  ├── is_reward_eligible: bool           전화번호 인증 시 확정, 이후 불변
  ├── is_adult_verified: bool
  ├── is_withdrawn: bool
  ├── credits
  │   ├── coin: number
  │   ├── gem: number
  │   └── ad_no_expiry: timestamp | null  광고끄기 만료 (결제시각 기준)
  ├── subscription
  │   ├── plan: "free" | "pro"
  │   ├── expires_at: timestamp | null
  │   └── next_gem_grant: timestamp | null
  ├── reward_flags
  │   ├── phone_verified: bool
  │   └── first_content_posted: bool
  ├── daily_status
  │   ├── last_daily_coin: timestamp | null
  │   ├── ad_watch_count: number
  │   └── last_ad_watch_date: string | null  "YYYY-MM-DD"
  └── created_at: timestamp

contents_public/{contentId}             ← Flutter 직접 구독
  ├── content_id: string
  ├── author_uid: string
  ├── title: string
  ├── synopsis: string
  ├── thumbnail_url: string | null
  ├── eval_score: number                 0~100 (total만, 상세 제외)
  ├── avg_rating: number                 0.0~5.0
  ├── rating_count: number
  ├── play_count: number
  ├── unique_user_count: number
  ├── is_published: bool
  ├── is_adult: bool
  ├── is_hidden: bool
  ├── is_featured: bool                  오늘의 기대작 (90점+, 24시간)
  ├── featured_until: timestamp | null
  ├── is_trending: bool                  최신 인기작 (최대 7일)
  ├── trending_until: timestamp | null
  └── created_at: timestamp

contents_private/{contentId}            ← 완전 차단 (백엔드만)
  ├── context: string                    AI Layer1 프롬프트
  ├── characters: array                  external + internal 전체
  ├── background: map
  ├── eval_detail: map                   상세 점수 (originality 등)
  ├── revenue_rate: number               5 | 10 | 20 | 30
  └── viral_reward_granted: bool

gameSessions/{uid}_{contentId}          ← Flutter Stream 구독 (본인만)
  ├── session_id: string
  ├── uid: string
  ├── content_id: string
  ├── slot: number                       1~3
  ├── current_scene                      백엔드가 AI 완료 후 Write
  │   ├── status: "ready"|"processing"|"error"
  │   ├── scene_id: string
  │   ├── situation: string
  │   ├── characters_on_scene: array
  │   ├── dialogue: array
  │   ├── choices: array
  │   ├── ai_understood: string | null
  │   └── background_image_url: string | null
  ├── layer2_state
  │   ├── location: string
  │   ├── turn_count: number
  │   ├── rating_popup_count: number     0~3 (서버 관리)
  │   ├── unlocked_characters: array
  │   ├── choices_history: array         최근 20턴
  │   └── session_started_at: timestamp
  └── updated_at: timestamp

ratings/{contentId}                     ← Flutter 읽기 허용
  ├── avg_rating: number
  └── rating_count: number

  └── reviews/{uid}                     ← 완전 차단
      ├── score: number
      └── created_at: timestamp

ai_logs/{logId}                         ← 완전 차단 (백엔드 내부)
  ├── uid: string
  ├── request_type: string
  ├── cost_krw: number
  ├── success: bool
  └── created_at: timestamp
```

---

## 3. API 명세서 (방어 로직 포함 최종본)

### 공통 규칙

```
Base URL:     https://api.liv-ay.com/api/v1
인증:          Authorization: Bearer {Firebase ID Token}
Content-Type: application/json
```

### 에러 코드 전체

| 코드 | 의미 | Flutter 처리 |
|------|------|------------|
| 400 | 잘못된 요청 | 에러 메시지 표시 |
| 401 | 토큰 만료/없음 | 자동 토큰 갱신 후 재시도 |
| 402 | 재화 부족 | **상점 팝업** 강제 표시 |
| 403 | 권한 없음 | 성인인증 안내 등 |
| 404 | 없는 리소스 | — |
| 409 | 중복 요청 | detail 메시지 표시 |
| 429 | 한도 초과 | "내일 다시 시도" 안내 |
| 500 | 서버 오류 | 재시도 버튼 표시 |

---

### Auth

#### POST /auth/register
```json
Request:  { "nickname": "string", "device_id": "string | unknown_device" }
Response: { "message": "string", "uid": "string" }
```

#### GET /auth/me
```json
Response: {
  "uid": "string",
  "nickname": "string",
  "subscription_plan": "free | pro",
  "coin": 150,
  "gem": 3,
  "is_adult_verified": false,
  "is_reward_eligible": false
}
```

#### POST /auth/phone-verify
```json
Request:  { "phone_number": "+821012345678" }
// E.164 또는 국내형 둘 다 허용 — 백엔드에서 자동 정규화

Response 200: {
  "message": "string",
  "reward_granted": true,    // true면 50코인 지급됨
  "coin_balance": 200        // 현재 잔액 (프론트 동기화용)
}
Error 409: { "detail": "인증할 수 없는 번호입니다. 다른 번호를 사용해 주세요." }
// 이유 불문 동일 메시지 (어뷰징 정보 미노출)
```

#### POST /auth/daily-coin
```json
Response: { "message": "string", "coin_balance": 200 }
Error 429: 이미 수령
```

#### POST /auth/ad-watch
```json
Response: { "message": "string", "coin_balance": 170 }
Error 429: 하루 5회 초과
```

#### POST /auth/gem-to-coin?gem_amount=2
```json
Response: { "message": "string", "coin_balance": 250 }
Error 400: 보석 부족
```

#### POST /auth/withdraw
```json
Response: { "message": "string", "scheduled_deletion_at": "ISO8601" }
```

#### DELETE /auth/withdraw
```json
Response: { "message": "string" }
```

---

### Content

#### GET /content/list
```
Query: page=1 & size=20 & featured=false & trending=false & adult=false
```
```json
Response: {
  "items": [{
    "content_id": "cnt_001",
    "author_uid": "string",
    "title": "string",
    "synopsis": "string",
    "thumbnail_url": "string | null",
    "eval_score": 87,
    "avg_rating": 4.2,
    "rating_count": 34,
    "is_adult": false,
    "is_featured": false,
    "is_trending": true,
    "play_count": 1240,
    "created_at": "ISO8601"
  }],
  "total": 340,
  "page": 1,
  "size": 20
}
```

#### GET /content/{content_id}
```json
Response: {
  "content_id": "string",
  "author_uid": "string",
  "title": "string",
  "synopsis": "string",
  "context": "string",          // AI 프롬프트 포함 (API 경유만 제공)
  "characters": [{
    "character_id": "string",
    "external": { "name": "string", "gender": "string", "age": 28 },
    "internal": { "appearance": "string", "mood": "string", ... },
    "is_protagonist": false
  }],
  "background": { "era": "string", "time_of_day": "string", ... },
  "is_adult": false,
  "avg_rating": 4.2,
  "rating_count": 34
}
Error 403: 성인 미인증
```

#### POST /content
```json
Request: {
  "title": "string (1~100자)",
  "synopsis": "string (10~500자)",
  "context": "string (50자 이상)",
  "characters": [{ "external": {...}, "internal": {...} }],
  "background": { "era": "string", "time_of_day": "string", "special": "string", "description": "string" },
  "is_adult": false
}
Response 201: { "content_id": "string", "message": "string" }
```

#### POST /content/{content_id}/evaluate
```json
Response: {
  "total": 87,
  "originality": 22,
  "immersion": 23,
  "character_appeal": 21,
  "interactivity": 21,
  "is_published": true,
  "is_featured": false,
  "next_eval_allowed_at": "ISO8601",
  "message": "string"
}
Error 429: 1시간 미경과
```

#### POST /content/rate
```json
Request:  { "content_id": "string", "score": 4 }
Response: { "message": "string", "score": 4 }
Error 409: 이미 평가함
```

---

### Game

#### POST /game/start
```json
Request: { "content_id": "string", "slot": 1, "force_new": false }
Response: {
  "session_id": "string",
  "slot": 1,
  "is_new": true,
  "first_scene": { ...GameScene }
}
Error 409: 슬롯 3개 꽉 참
// Flutter: DELETE /game/sessions/{content_id} 후 재요청
```

#### POST /game/next  ⭐ 핵심
```json
Request: {
  "session_id": "string",
  "content_id": "string",
  "choice_id": 1,              // 선택지 ID (1~N)
  "custom_text": "string"      // choice_id=custom일 때만 — 10코인 차감
}

Response: {
  // 장면 데이터
  "scene_id": "string",
  "status": "ready",
  "situation": "string",
  "characters_on_scene": [{
    "character_id": "string",
    "index": 0,
    "current_state": {
      "mood": "string",
      "outfit": "string",
      "position": "center",
      "position_index": 0
    },
    "image_url": "string | null"
  }],
  "dialogue": [{ "character_id": "string", "text": "string" }],
  "choices": [
    { "id": 1, "text": "string", "is_custom": false },
    { "id": 2, "text": "string", "is_custom": false },
    { "id": 3, "text": "직접 입력", "is_custom": true }
  ],
  "ai_understood": "string | null",
  "background_image_url": "string | null",

  // 서버 통제 필드 ← Flutter는 이 값으로만 동작
  "coin_spent": 10,             // 이번 요청에서 차감된 코인 (0 or 10)
  "coin_balance": 140,          // 차감 후 현재 잔액 → 프론트 잔액 덮어씌우기
  "should_show_rating": false,  // true면 즉시 평가 팝업 표시
  "turn_count": 6               // 현재 턴 수 (서버 기준)
}

Error 402: 코인 부족 → 상점 팝업
Error 429: 일일 한도 초과 (100회/일)
```

#### GET /game/sessions
```json
Response: {
  "sessions": [{
    "slot": 1,
    "session_id": "string",
    "content_id": "string",
    "content_title": "string",
    "turn_count": 42,
    "updated_at": "ISO8601"
  }]
}
```

#### DELETE /game/sessions/{content_id}
```json
Response: { "message": "string" }
```

#### POST /game/chat/{character_id}
```json
Request:  { "content_id": "string", "message": "string (200자 이하)" }
Response: { "character_id": "string", "reply": "string", "character_mood": "string" }
Error 403: 해금되지 않은 캐릭터
```

---

### Image

#### GET /image/styles
```json
Response: {
  "styles": [
    { "id": "anime", "label": "애니메이션", "preview_url": "string | null" },
    { "id": "watercolor", "label": "수채화", "preview_url": "string | null" },
    { "id": "sketch", "label": "스케치", "preview_url": "string | null" },
    { "id": "realistic", "label": "실사", "preview_url": "string | null" }
  ]
}
```

#### POST /image/generate
```json
Request: {
  "content_id": "string",
  "target": "character | background",
  "character_id": "string",    // target=character 시 필수
  "style": "anime",
  "prompt_override": "string | null"
}
Response: {
  "image_url": "string",       // WebP CDN URL
  "gem_spent": 1,              // 0이면 캐시 히트
  "gem_balance": 2,            // 차감 후 현재 보석 잔액
  "style": "anime",
  "is_cached": false
}
Error 402: 보석 부족 → 상점 팝업
Error 429: 일일 20회 초과
// 생성 실패 시 백엔드에서 자동 환불 (별도 요청 불필요)
```

---

### Credit

#### GET /credit/products
```json
Response: {
  "products": [
    { "product_id": "gem_1_1100",  "label": "1보석 + 1시간 광고 끄기",  "price_krw": 1100,  "gem": 1,  "ad_off_hours": 1 },
    { "product_id": "gem_6_5500",  "label": "6보석 + 24시간 광고 끄기", "price_krw": 5500,  "gem": 6,  "ad_off_hours": 24 },
    { "product_id": "gem_30_22000","label": "30보석 + 7일 광고 끄기",   "price_krw": 22000, "gem": 30, "ad_off_hours": 168 },
    { "product_id": "pro_monthly", "label": "프로 구독",                 "price_krw": 29000, "first_month_price_krw": 22000, "gem_monthly": 60 }
  ]
}
```

#### POST /credit/purchase
```json
Request: {
  "product_id": "gem_6_5500",
  "store": "google_play | app_store",
  "store_receipt": "string (영수증 원문)"
}
Response: {
  "message": "string",
  "gem_balance": 9,
  "ad_off_until": "ISO8601 | null"
}
// 광고 끄기: 결제 시각 기준 + 시간 (중첩 불가 — 기존 잔여 시간 무시)
```

#### GET /credit/transactions?page=1&size=20&currency=coin
```json
Response: {
  "items": [{
    "tx_id": "string",
    "type": "daily_coin | ad_watch | ...",
    "currency": "coin | gem",
    "amount": 50,
    "balance_after": 200,
    "expires_at": "ISO8601 | null",
    "created_at": "ISO8601"
  }],
  "total": 85
}
```

#### GET /credit/revenue  (프로 등급만)
```json
Response: {
  "total_revenue_coin": 3200,
  "cashable_coin": 2800,
  "pending_coin": 400,
  "excluded_coin": 150,
  "revenue_rate": 10,
  "rank": 87,
  "next_rank_threshold": 100
}
Error 403: 프로 등급 아님
```

#### POST /credit/cashout  (프로 등급만)
```json
Request: {
  "coin_amount": 10000,
  "bank_code": "string",
  "account_number": "string",
  "account_holder": "string",
  "resident_number_last": "string (7자리)"
}
Response: {
  "cashout_id": "string",
  "coin_amount": 10000,
  "krw_amount": 1000,
  "withholding_tax": 33,
  "net_amount": 967,
  "message": "string"
}
```

---

## 4. 보안 구조 + Cloud Run 연동

```
Flutter
  │
  │ 1. Firebase Auth SDK로 소셜/이메일 로그인
  │    → ID Token 발급 (1시간 유효, 자동 갱신)
  │
  │ 2. 모든 API 요청: Authorization: Bearer {idToken}
  │
  ▼
Cloud Run (FastAPI)
  │
  │ 3. Firebase Admin SDK로 토큰 검증
  │    → uid 추출 → AuthenticatedUser 객체
  │
  │ 4. 비즈니스 로직 처리
  │    재화: Firestore Transaction (동시성 보장)
  │    AI:   예산 캡 → 유저 한도 → Vertex AI 호출
  │
  │ 5. 결과 Write → Firestore (Admin SDK, Rules 우회)
  │
  ▼
Firestore
  │
  │ 6. Flutter Firestore SDK Stream 감지
  │    (gameSessions 변경 → 화면 자동 업데이트)
  │
  ▼
Flutter UI 갱신
```

### Firestore Rules 핵심 원칙

```javascript
// 모든 컬렉션의 쓰기는 완전 차단
allow write: if false;  // 예외 없음

// 읽기 허용 컬렉션
users/{uid}          → 본인만
contents_public      → 인증된 전체 (성인물은 인증자만)
gameSessions/{doc}   → uid로 시작하는 문서만
ratings/{contentId}  → 인증된 전체
```

### Cloud Run 설정 요약

```
min-instances: 1    Cold Start 방지
max-instances: 10   비용 캡
memory: 512Mi
cpu: 1
concurrency: 80     인스턴스당 동시 요청
timeout: 60s        AI 생성 타임아웃
```

---

## 5. Flutter 구현 체크리스트

### 반드시 지켜야 할 원칙

```dart
// ✅ 올바른 방식 — 서버 응답으로 잔액 갱신
final res = await api.post('/game/next', body);
coinBalance = res['coin_balance'];  // 서버 값으로 덮어쓰기

// ❌ 금지 — 클라이언트에서 계산
coinBalance -= 10;  // 절대 금지

// ✅ 올바른 방식 — 서버 플래그로 팝업 제어
if (res['should_show_rating'] == true) {
  showRatingPopup();
}

// ❌ 금지 — 클라이언트에서 턴 수 계산
if (localTurnCount >= 5) showRatingPopup();  // 절대 금지

// ✅ Firestore는 Display Only
FirebaseFirestore.instance
  .collection('gameSessions')
  .doc('${uid}_${contentId}')
  .snapshots()  // 읽기만
  .listen((snap) => updateUI(snap));

// ❌ 금지 — Firestore 직접 쓰기
FirebaseFirestore.instance
  .collection('gameSessions')
  .doc(id)
  .set(data);  // 절대 금지 — Rules에서 차단됨
```

### 에러 처리 전역 인터셉터

```dart
// Dio interceptor
onError: (error, handler) {
  switch (error.response?.statusCode) {
    case 401:
      // 토큰 갱신 후 재시도
      await refreshToken();
      return handler.resolve(await retry(error.requestOptions));
    case 402:
      // 재화 부족 → 상점 팝업 (전역)
      showStorePopup();
      break;
    case 429:
      // 한도 초과
      showSnackbar(error.response?.data['detail']);
      break;
    default:
      handler.next(error);
  }
}
```

### 코인/보석 표시 (Firestore Stream)

```dart
// 실시간 표시는 Firestore로, 갱신은 API 응답으로
StreamBuilder(
  stream: FirebaseFirestore.instance
    .collection('users').doc(uid).snapshots(),
  builder: (context, snap) {
    final credits = snap.data?['credits'];
    return CreditWidget(
      coin: credits?['coin'] ?? 0,
      gem: credits?['gem'] ?? 0,
    );
  },
)
```

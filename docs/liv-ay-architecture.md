# Liv-ay (라이브에이) — Flutter 프론트엔드 개발 가이드
> 작성 대상: Flutter 개발팀 (Gemini)
> 백엔드: Python FastAPI / Cloud Run
> 최종 수정: 2026-05

---

## 목차
1. 전체 시스템 아키텍처
2. Flutter ↔ Backend 연결 구조
3. Firestore 데이터 구조
4. API 명세서 (전체)
5. 게임 플레이 흐름
6. 이미지 연출 가이드
7. 크레딧 시스템 정리
8. 주의사항 및 보안

---

## 1. 전체 시스템 아키텍처

```
┌─────────────────────────────────────────────────────────────┐
│                     Flutter Client                          │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────┐   │
│  │  Auth UI │  │ Game UI  │  │Content UI│  │Credit UI │   │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘  └────┬─────┘   │
│       │              │              │              │         │
│  ┌────▼──────────────▼──────────────▼──────────────▼─────┐ │
│  │           Firebase Auth SDK (소셜/이메일 로그인)        │ │
│  │           Firestore SDK (실시간 상태 동기화)            │ │
│  └────────────────────────┬───────────────────────────────┘ │
└───────────────────────────┼─────────────────────────────────┘
                            │ HTTP (Bearer Token)
                            ▼
┌─────────────────────────────────────────────────────────────┐
│              Cloud Run — FastAPI Backend                    │
│                                                             │
│  /api/v1/auth/*     계정·크레딧 관리                        │
│  /api/v1/content/*  콘텐츠 CRUD·평가                        │
│  /api/v1/game/*     게임플레이·AI 대화                       │
│  /api/v1/image/*    이미지 생성                              │
│  /api/v1/credit/*   결제·정산                                │
│                                                             │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────────┐  │
│  │  Vertex AI   │  │  Replicate   │  │  Secret Manager  │  │
│  │  (Gemini)    │  │  (Animagine) │  │  (API Keys)      │  │
│  └──────────────┘  └──────────────┘  └──────────────────┘  │
└─────────────────────────────────────────────────────────────┘
                            │
                            ▼
┌─────────────────────────────────────────────────────────────┐
│                    Google Cloud                             │
│  Firestore (DB)  │  Cloud Storage (이미지)  │  CDN (WebP)  │
└─────────────────────────────────────────────────────────────┘
```

### 핵심 원칙
- **AI 호출은 백엔드에서만**: 클라이언트는 결과만 수신
- **인증**: Firebase ID Token → 백엔드 검증 → 처리
- **이미지**: 배경/캐릭터 별도 관리, 프론트에서 합성 연출
- **크레딧 차감**: 선차감 후처리 (실패 시 자동 롤백)

---

## 2. Flutter ↔ Backend 연결 구조

### 2-1. 인증 흐름

```
Flutter                          Firebase Auth           Backend
  │                                    │                    │
  │── 소셜/이메일 로그인 ──────────────►│                    │
  │◄─ ID Token 발급 ──────────────────│                    │
  │                                    │                    │
  │── POST /auth/register (Bearer ID Token) ──────────────►│
  │   { nickname, device_id }          │                    │
  │◄─ { uid, message } ──────────────────────────────────-─│
```

### 2-2. HTTP 요청 기본 구조 (Dart)

```dart
// lib/core/api_client.dart

class ApiClient {
  static const String baseUrl = 'https://api.liv-ay.com/api/v1';
  final FirebaseAuth _auth = FirebaseAuth.instance;

  Future<Map<String, String>> _headers() async {
    final token = await _auth.currentUser?.getIdToken();
    return {
      'Content-Type': 'application/json',
      'Authorization': 'Bearer $token',
    };
  }

  Future<dynamic> get(String path) async {
    final res = await http.get(
      Uri.parse('$baseUrl$path'),
      headers: await _headers(),
    );
    return _handle(res);
  }

  Future<dynamic> post(String path, Map<String, dynamic> body) async {
    final res = await http.post(
      Uri.parse('$baseUrl$path'),
      headers: await _headers(),
      body: jsonEncode(body),
    );
    return _handle(res);
  }

  dynamic _handle(http.Response res) {
    if (res.statusCode >= 200 && res.statusCode < 300) {
      return jsonDecode(res.body);
    }
    final err = jsonDecode(res.body);
    throw ApiException(res.statusCode, err['detail'] ?? 'Unknown error');
  }
}
```

### 2-3. 주요 모델 JSON 구조

#### UserProfile
```json
{
  "uid": "abc123",
  "nickname": "라이브에이",
  "subscription_plan": "free",
  "coin": 150,
  "gem": 3,
  "is_adult_verified": false
}
```

#### Content (목록)
```json
{
  "content_id": "cnt_001",
  "author_uid": "abc123",
  "title": "달빛 아래 검사",
  "synopsis": "조선시대 금부도사와 선비의 이야기",
  "eval_score": 87,
  "is_adult": false,
  "is_featured": false,
  "play_count": 1240,
  "created_at": "2026-05-01T09:00:00Z"
}
```

#### Content (상세 — 게임용)
```json
{
  "content_id": "cnt_001",
  "author_uid": "abc123",
  "title": "달빛 아래 검사",
  "context": "조선 중기, 의금부 도사 이준혁은...(세계관 전체)",
  "characters": [
    {
      "character_id": "char_001",
      "external": {
        "name": "이준혁",
        "gender": "male",
        "age": 28,
        "height": 178,
        "weight": 72
      },
      "internal": {
        "appearance": "날카로운 눈매, 단단한 턱선",
        "body_type": "탄탄한 근육질",
        "hair": "단정히 묶은 상투",
        "outfit": "검은 직령포",
        "mood": "냉정",
        "physical_condition": "healthy",
        "relationships": {
          "주인공": "심문 대상이자 점차 관심을 갖게 되는 인물"
        },
        "base_image_url": "https://cdn.liv-ay.com/chars/char_001.webp"
      },
      "is_protagonist": false
    }
  ],
  "background": {
    "era": "korea_three_kingdoms",
    "time_of_day": "midnight",
    "special": "real_history",
    "description": "달빛이 비치는 의금부 마당",
    "image_url": "https://cdn.liv-ay.com/bg/bg_joseon_night.webp"
  },
  "is_adult": false,
  "revenue_rate": 10
}
```

#### GameScene (게임 진행 응답)
```json
{
  "scene_id": "scene_042",
  "session_id": "sess_abc",
  "situation": "이준혁이 당신을 날카롭게 응시하며 팔짱을 낀다.",
  "characters_on_scene": [
    {
      "character_id": "char_001",
      "index": 0,
      "current_state": {
        "mood": "suspicious",
        "outfit": "검은 직령포",
        "position": "center",
        "position_index": 0
      },
      "image_url": "https://cdn.liv-ay.com/chars/char_001_suspicious.webp"
    },
    {
      "character_id": "char_002",
      "index": 1,
      "current_state": {
        "mood": "nervous",
        "outfit": "흰 도포",
        "position": "right",
        "position_index": 1
      },
      "image_url": "https://cdn.liv-ay.com/chars/char_002_nervous.webp"
    }
  ],
  "dialogue": [
    {
      "character_id": "char_001",
      "text": "어디서 왔다 하였느냐. 다시 한번 말해보아라."
    }
  ],
  "choices": [
    { "id": 1, "text": "당당하게 눈을 마주치며 대답한다" },
    { "id": 2, "text": "시선을 피하며 작은 목소리로 답한다" },
    { "id": 3, "text": "직접 입력" }
  ],
  "ai_understood": null,
  "background_image_url": "https://cdn.liv-ay.com/bg/bg_joseon_night.webp",
  "coin_spent": 0
}
```

#### GameInput (유저 → 서버)
```json
{
  "session_id": "sess_abc",
  "content_id": "cnt_001",
  "choice_id": 3,
  "custom_text": "저는 한양에서 온 상인이옵니다."
}
```

#### ImageGenerateRequest
```json
{
  "content_id": "cnt_001",
  "character_id": "char_001",
  "style": "anime",
  "prompt_override": null
}
```

#### ImageGenerateResponse
```json
{
  "image_url": "https://cdn.liv-ay.com/generated/img_xyz.webp",
  "gem_spent": 1,
  "gem_balance": 2
}
```

#### CreditPurchase (결제)
```json
{
  "product_id": "gem_6_5500",
  "store_receipt": "...(앱스토어 영수증 원문)"
}
```

#### Transaction (거래내역)
```json
{
  "tx_id": "tx_abc123",
  "type": "daily_coin",
  "currency": "coin",
  "amount": 50,
  "balance_after": 200,
  "expires_at": "2026-05-04T09:00:00Z",
  "created_at": "2026-05-03T09:00:00Z"
}
```

---

## 3. Firestore 데이터 구조

Flutter는 일부 데이터를 Firestore SDK로 **직접 실시간 구독** 가능.
게임 상태, 크레딧 잔액 등 빈번하게 바뀌는 데이터에 활용.

```
Firestore
├── users/{uid}
│   ├── nickname: string
│   ├── credits
│   │   ├── coin: number
│   │   ├── gem: number
│   │   └── ad_no_expiry: timestamp | null
│   ├── subscription
│   │   ├── plan: "free" | "pro"
│   │   └── expires_at: timestamp | null
│   ├── reward_flags
│   │   ├── phone_verified: bool
│   │   └── first_content_posted: bool
│   ├── daily_status
│   │   ├── last_daily_coin: timestamp | null
│   │   ├── ad_watch_count: number
│   │   └── last_ad_watch_date: "YYYY-MM-DD" | null
│   └── is_adult_verified: bool
│
│  ※ 콘텐츠는 보안·비용을 위해 2개 컬렉션으로 물리적 분리
│
├── contents_public/{contentId}        ← Flutter SDK 직접 읽기 허용
│   ├── title: string
│   ├── synopsis: string
│   ├── author_uid: string
│   ├── thumbnail_url: string
│   ├── eval_score: number             (total만, 상세 점수 제외)
│   ├── play_count: number
│   ├── is_adult: bool
│   ├── is_featured: bool
│   ├── is_published: bool
│   └── created_at: timestamp
│
├── contents_private/{contentId}       ← 백엔드 API 경유만 허용 (Firestore Rules 차단)
│   ├── context: string                (세계관 전체 — AI 프롬프트)
│   ├── characters_external: array     (이름/성별/나이 등 공개 정보)
│   ├── characters_internal: array     (외모/성격/관계 — AI용 숨겨진 프롬프트)
│   ├── background: map
│   ├── revenue_rate: number
│   └── eval_detail: map              (originality/immersion 등 상세 점수)
│
├── gameSessions/{uid}_{contentId}     ← Flutter SDK Stream 구독 허용 (본인 문서만)
│   ├── session_id: string
│   ├── slot: number                   (1~3)
│   ├── current_scene: map             (백엔드가 AI 처리 완료 후 Write)
│   │   ├── scene_id: string
│   │   ├── situation: string
│   │   ├── characters_on_scene: array
│   │   ├── dialogue: string
│   │   ├── choices: array
│   │   ├── background_image_url: string
│   │   └── status: "ready" | "processing"   (로딩 스피너 제어용)
│   ├── layer2_state
│   │   ├── location: string
│   │   ├── unlocked_characters: array
│   │   └── choices_history: array
│   └── updated_at: timestamp
│
└── transactions/{txId}
    ├── uid, type, currency
    ├── amount, balance_after
    ├── expires_at: timestamp | null
    └── created_at: timestamp
```

### Flutter Firestore 접근 권한 정리

| 컬렉션 | Flutter SDK | 용도 |
|--------|------------|------|
| `users/{uid}` | ✅ 본인만 읽기 | 크레딧·광고끄기 실시간 구독 |
| `contents_public` | ✅ 전체 읽기 | 홈 목록, 실시간 play_count |
| `contents_private` | ❌ 차단 | 백엔드 API만 접근 |
| `gameSessions/{uid}_*` | ✅ 본인만 읽기 | AI 응답 Stream 수신 |
| `transactions` | ❌ 차단 | API /credit/transactions 경유 |

### Flutter 실시간 구독 예시

```dart
// 1. 크레딧 실시간 구독
// lib/providers/credit_provider.dart
Stream<Map<String, dynamic>> watchCredits(String uid) {
  return FirebaseFirestore.instance
    .collection('users')
    .doc(uid)
    .snapshots()
    .map((snap) => snap.data()?['credits'] ?? {'coin': 0, 'gem': 0});
}

// 2. 게임 장면 실시간 구독 (AI 처리 완료를 Push로 수신)
// lib/providers/game_provider.dart
//
// 흐름:
//   Flutter → POST /game/next (유저 입력 전달)
//   Backend → Vertex AI 호출 (비동기 처리)
//   Backend → gameSessions 문서 Write (status: "ready")
//   Flutter ← Firestore Stream이 변경 감지 → 화면 자동 업데이트
//
// 장점: API timeout 걱정 없음, 타이핑 효과 등 UX 구현 용이
Stream<Map<String, dynamic>> watchGameScene(String uid, String contentId) {
  return FirebaseFirestore.instance
    .collection('gameSessions')
    .doc('${uid}_${contentId}')
    .snapshots()
    .map((snap) => snap.data()?['current_scene'] ?? {});
}

// 3. 홈 화면 콘텐츠 목록 (공개 컬렉션 직접 구독)
// lib/providers/home_provider.dart
Stream<List<Map<String, dynamic>>> watchFeaturedContents() {
  return FirebaseFirestore.instance
    .collection('contents_public')
    .where('is_featured', isEqualTo: true)
    .where('is_published', isEqualTo: true)
    .orderBy('play_count', descending: true)
    .snapshots()
    .map((snap) => snap.docs.map((d) => d.data()).toList());
}
```

---

## 4. API 명세서

### 공통 규칙

| 항목 | 내용 |
|------|------|
| Base URL | `https://api.liv-ay.com/api/v1` |
| 인증 | `Authorization: Bearer {Firebase ID Token}` |
| Content-Type | `application/json` |
| 에러 형식 | `{"detail": "에러 메시지"}` |

### 에러 코드

| HTTP | 의미 |
|------|------|
| 400 | 잘못된 요청 (파라미터 오류 등) |
| 401 | 인증 실패 (토큰 없음/만료) |
| 403 | 권한 없음 (성인 인증 필요 등) |
| 404 | 리소스 없음 |
| 409 | 중복 요청 (이미 가입됨 등) |
| 429 | 요청 한도 초과 (광고 5회 초과 등) |
| 500 | 서버 오류 |

---

### 4-1. Auth (계정·크레딧)

#### POST /auth/register
> Firebase Auth 가입 후 Firestore 프로필 생성. 소셜/이메일 로그인 완료 직후 1회 호출.

**Request**
```json
{
  "nickname": "라이브에이",
  "device_id": "device-uuid-optional"
}
```
**Response 200**
```json
{
  "message": "회원가입 완료",
  "uid": "firebase-uid"
}
```
**Error** `409` 이미 가입됨

---

#### GET /auth/me
> 내 프로필 조회 (코인·보석·구독 포함)

**Response 200**
```json
{
  "uid": "abc123",
  "nickname": "라이브에이",
  "subscription_plan": "free",
  "coin": 150,
  "gem": 3,
  "is_adult_verified": false
}
```

---

#### POST /auth/phone-verify
> 전화번호 인증 완료 처리 + 50코인 지급.
> 전제: 클라이언트에서 Firebase Phone Auth로 실제 인증 완료 후 호출.

**Request**
```json
{
  "phone_number": "01012345678"
}
```
**Response 200**
```json
{
  "message": "전화번호 인증 완료. 50코인이 지급되었습니다.",
  "coin_balance": 200
}
```
**Error** `409` 이미 인증된 번호

---

#### POST /auth/daily-coin
> 매일 50코인 수령. 24시간에 1회 제한. 유효기간 24시간.

**Response 200**
```json
{
  "message": "50코인이 지급되었습니다. (유효기간 24시간)",
  "coin_balance": 200
}
```
**Error** `429` 이미 오늘 수령함

---

#### POST /auth/ad-watch
> 광고 시청 완료 후 호출. 20코인. 하루 최대 3회. 유효기간 24시간.

**Response 200**
```json
{
  "message": "20코인이 지급되었습니다. (유효기간 24시간)",
  "coin_balance": 170
}
```
**Error** `429` 오늘 5회 초과

---

#### POST /auth/gem-to-coin
> 보석 → 코인 교환. 1보석 = 50코인.

**Query Params** `gem_amount=2`

**Response 200**
```json
{
  "message": "2보석을 100코인으로 교환했습니다.",
  "coin_balance": 250
}
```

---

#### POST /auth/withdraw
> 탈퇴 요청. 24시간 보류 후 실제 삭제.

**Response 200**
```json
{
  "message": "탈퇴가 요청되었습니다. 24시간 후 계정이 삭제됩니다.",
  "scheduled_deletion_at": "2026-05-04T09:00:00Z"
}
```

---

#### DELETE /auth/withdraw
> 탈퇴 취소. 24시간 이내에만 가능.

**Response 200**
```json
{ "message": "탈퇴 요청이 취소되었습니다." }
```

---

### 4-2. Content (콘텐츠 관리)

#### GET /content/list
> 콘텐츠 목록 조회.

**Query Params**

| 파라미터 | 타입 | 설명 |
|---------|------|------|
| page | int | 페이지 (기본 1) |
| size | int | 페이지 크기 (기본 20) |
| featured | bool | 이번 주 기대작만 |
| adult | bool | 성인 콘텐츠 포함 (인증 필요) |

**Response 200**
```json
{
  "items": [/* ContentSummary 배열 */],
  "total": 340,
  "page": 1,
  "size": 20
}
```

---

#### GET /content/{content_id}
> 콘텐츠 상세 (게임 시작용 전체 데이터)

**Response 200** → Content 상세 JSON (§2-3 참조)

**Error** `403` 성인 콘텐츠 + 미인증, `404` 없음

---

#### POST /content
> 콘텐츠 생성 (작가 전용)

**Request**
```json
{
  "title": "달빛 아래 검사",
  "synopsis": "조선시대 금부도사와 선비의 이야기...",
  "context": "조선 중기, 의금부 도사 이준혁은...(전체 세계관)",
  "characters": [
    {
      "external": {
        "name": "이준혁",
        "gender": "male",
        "age": 28,
        "height": 178,
        "weight": 72
      },
      "internal": {
        "appearance": "날카로운 눈매",
        "body_type": "탄탄한 근육질",
        "hair": "단정히 묶은 상투",
        "outfit": "검은 직령포",
        "mood": "냉정",
        "physical_condition": "healthy",
        "relationships": { "주인공": "심문 대상" }
      },
      "is_protagonist": false
    }
  ],
  "background": {
    "era": "korea_three_kingdoms",
    "time_of_day": "midnight",
    "special": "real_history",
    "description": "달빛이 비치는 의금부 마당"
  },
  "is_adult": false,
  "revenue_rate": 10
}
```

**Response 201**
```json
{
  "content_id": "cnt_001",
  "message": "콘텐츠가 생성되었습니다. 흥행 기대치 평가 후 등록 가능합니다."
}
```

---

#### PATCH /content/{content_id}
> 콘텐츠 수정. 퍼블리시 전에만 가능.

**Request** (변경할 필드만)
```json
{
  "title": "수정된 제목",
  "is_adult": true
}
```

---

#### DELETE /content/{content_id}
> 콘텐츠 삭제 (본인만)

---

#### POST /content/{content_id}/evaluate
> 흥행 기대치 평가 요청. AI가 0~100점 채점.
> 60점 이상 → 등록 가능. 90점 이상 → 이번 주 기대작.
> 재평가는 1시간 후 가능.

**Response 200**
```json
{
  "total": 87,
  "originality": 22,
  "immersion": 23,
  "character_appeal": 21,
  "interactivity": 21,
  "is_published": true,
  "is_featured": false,
  "next_eval_allowed_at": "2026-05-03T10:00:00Z",
  "message": "등록되었습니다."
}
```
**Error** `429` 1시간 미경과

---

#### POST /content/{content_id}/publish
> 60점 이상 평가 후 퍼블리시 (등록)

**Response 200**
```json
{ "message": "콘텐츠가 공개되었습니다." }
```

---

#### POST /content/{content_id}/report
> 저작권 침해/부적절 신고

**Request**
```json
{
  "reason": "copyright",
  "description": "해당 캐릭터는 제 원작입니다."
}
```

---

### 4-3. Game (게임 플레이)

#### POST /game/start
> 게임 세션 시작 또는 이어하기.
> 진행사항 저장 슬롯 기본 3개. 꽉 차면 클라이언트가 슬롯 선택 후 재호출.

**Request**
```json
{
  "content_id": "cnt_001",
  "slot": 1
}
```

**Response 200**
```json
{
  "session_id": "sess_abc",
  "slot": 1,
  "is_new": true,
  "first_scene": { /* GameScene */ }
}
```
**Error** `409` 슬롯 꽉 참 → 클라이언트에서 슬롯 선택 UI 표시 후 재요청

---

#### POST /game/next
> 유저 입력 전달 → AI가 다음 장면 생성.
> 선택지 선택 또는 직접 텍스트 입력.
> 직접 텍스트 입력 시 10코인 차감.

**Request**
```json
{
  "session_id": "sess_abc",
  "content_id": "cnt_001",
  "choice_id": 3,
  "custom_text": "저는 한양에서 온 상인이옵니다."
}
```

**Response 200** → GameScene JSON (§2-3 참조)

**Error** `402` 코인 부족

---

#### GET /game/sessions
> 내 저장된 게임 세션 목록 (최대 3개)

**Response 200**
```json
{
  "sessions": [
    {
      "slot": 1,
      "content_id": "cnt_001",
      "content_title": "달빛 아래 검사",
      "current_scene": "scene_042",
      "updated_at": "2026-05-03T08:00:00Z"
    }
  ]
}
```

---

#### DELETE /game/sessions/{slot}
> 세션 삭제 (새 게임 슬롯 확보)

---

#### POST /game/chat/{character_id}
> 해금된 캐릭터와 1:1 대화. 게임 컨텍스트 외부의 개별 채팅.

**Request**
```json
{
  "content_id": "cnt_001",
  "message": "오늘 기분이 어때?"
}
```

**Response 200**
```json
{
  "character_id": "char_001",
  "reply": "...(캐릭터 대사)",
  "character_mood": "neutral"
}
```

---

### 4-4. Image (이미지 생성)

#### POST /image/generate
> AI 이미지 생성. 1보석 차감. 실패 시 100% 자동 환불.

**Request**
```json
{
  "content_id": "cnt_001",
  "character_id": "char_001",
  "style": "anime",
  "prompt_override": null
}
```

**style 옵션**: `anime` / `watercolor` / `sketch` / `realistic`

**Response 200**
```json
{
  "image_url": "https://cdn.liv-ay.com/generated/img_xyz.webp",
  "gem_spent": 1,
  "gem_balance": 2
}
```
**Error** `402` 보석 부족

---

#### GET /image/styles
> 지원 화풍 목록 조회

**Response 200**
```json
{
  "styles": [
    { "id": "anime", "label": "애니메이션", "preview_url": "..." },
    { "id": "watercolor", "label": "수채화", "preview_url": "..." }
  ]
}
```

---

### 4-5. Credit (결제·정산)

#### GET /credit/products
> 인앱 결제 상품 목록

**Response 200**
```json
{
  "products": [
    {
      "product_id": "gem_1_1100",
      "label": "1보석 + 1시간 광고 끄기",
      "price_krw": 1100,
      "gem": 1,
      "ad_off_hours": 1
    },
    {
      "product_id": "gem_6_5500",
      "label": "6보석 + 24시간 광고 끄기",
      "price_krw": 5500,
      "gem": 6,
      "ad_off_hours": 24
    },
    {
      "product_id": "gem_30_22000",
      "label": "30보석 + 7일 광고 끄기",
      "price_krw": 22000,
      "gem": 30,
      "ad_off_hours": 168
    },
    {
      "product_id": "pro_monthly",
      "label": "프로 구독 (월 29,000원 / 첫달 22,000원)",
      "price_krw": 29000,
      "first_month_price_krw": 22000,
      "gem_monthly": 60
    }
  ]
}
```

---

#### POST /credit/purchase
> 인앱 결제 완료 후 영수증 검증 및 크레딧 지급

**Request**
```json
{
  "product_id": "gem_6_5500",
  "store": "google_play",
  "store_receipt": "...(영수증 원문 Base64)"
}
```

**Response 200**
```json
{
  "message": "6보석이 지급되었습니다.",
  "gem_balance": 9,
  "ad_off_until": "2026-05-04T10:00:00Z"
}
```

---

#### GET /credit/transactions
> 거래 내역 조회

**Query Params** `page=1&size=20&currency=coin`

**Response 200**
```json
{
  "items": [/* Transaction 배열 */],
  "total": 85
}
```

---

#### GET /credit/revenue
> 크리에이터 수익 조회 (프로 등급)

**Response 200**
```json
{
  "total_revenue_coin": 3200,
  "cashable_coin": 2800,
  "pending_coin": 400,
  "revenue_rate": 10
}
```

---

## 5. 게임 플레이 흐름

```
Flutter                          Backend                    Firestore
  │                                 │                           │
  │─ POST /game/start ─────────────►│                           │
  │                    [첫 장면 생성]│                           │
  │                                 │── Write current_scene ───►│
  │◄─ { session_id, slot } ────────│   status: "ready"         │
  │                                 │                           │
  │  [gameSessions Stream 구독 시작]│                           │
  │─────────────────────────────────────── Stream listen ──────►│
  │◄─────────────────────────────────── current_scene 수신 ─────│
  │  [장면 렌더링]                  │                           │
  │  배경 이미지 표시               │                           │
  │  캐릭터 이미지 오버레이          │                           │
  │  상황설명·대사·선택지 출력       │                           │
  │                                 │                           │
  │─ POST /game/next ──────────────►│                           │
  │   (선택지 or 텍스트)            │── Write status: ─────────►│
  │                                 │   "processing"            │
  │  [로딩 스피너 표시]             │                           │
  │◄─ status: "processing" 감지 ───────────────────────────────│
  │                    [AI 처리]    │                           │
  │                  Vertex AI 호출 │                           │
  │                  Layer1+2+3     │                           │
  │                                 │── Write current_scene ───►│
  │                                 │   status: "ready"         │
  │◄─ status: "ready" 감지 ────────────────────────────────────│
  │  [다음 장면 자동 렌더링]         │                           │
  │  [반복]                         │                           │
```

> **핵심**: Flutter는 `POST /game/next` 응답을 기다리지 않습니다.
> 백엔드가 Firestore에 Write하는 순간 Stream이 자동으로 화면을 업데이트합니다.
> API timeout 문제 없음, 타이핑 효과·로딩 스피너 구현이 자연스럽습니다.

### 게임 장면 구성 요소 (Flutter UI)

```
┌─────────────────────────────────────┐
│  [배경 이미지 — 전체 화면]            │
│                                     │
│         [캐릭터 이미지]               │
│     (배경 위 오버레이, 하단 정렬)      │
│                                     │
│  ┌─────────────────────────────┐    │
│  │ 상황설명                     │    │
│  │ "이준혁이 날카롭게 응시한다."  │    │
│  └─────────────────────────────┘    │
│  ┌─────────────────────────────┐    │
│  │ 이준혁: "어디서 왔느냐?"      │    │
│  └─────────────────────────────┘    │
│  ┌──────────┐ ┌──────────┐         │
│  │ 선택지 1  │ │ 선택지 2 │         │
│  └──────────┘ └──────────┘         │
│  ┌─────────────────────────────┐    │
│  │ 직접 입력 (10코인)           │    │
│  └─────────────────────────────┘    │
└─────────────────────────────────────┘
```

---

## 6. 이미지 연출 가이드 (Flutter)

배경과 캐릭터 이미지는 **별도 관리**, Flutter에서 합성.

### 레이어 구조
```
Stack (
  배경 이미지           ← background_image_url
  캐릭터 이미지들        ← characters_on_scene[].image_url
  UI 오버레이 (대사박스)
)
```

### 캐릭터 연출 효과 (필수 구현)

```dart
// 등장 연출 예시
AnimatedContainer(
  duration: Duration(milliseconds: 300),
  // 흔들림 — 충격/놀람 표현
  transform: Matrix4.translationValues(shakeX, 0, 0),
  // 확대/축소 — 감정 강조
  child: Transform.scale(scale: scaleValue,
    // 이동/회전 — 위치 변화
    child: Transform.translate(offset: Offset(posX, posY),
      child: Transform.rotate(angle: rotationAngle,
        // 밝기/투명도 — 페이드/어두워짐
        child: Opacity(opacity: opacityValue,
          child: ColorFiltered(
            colorFilter: ColorFilter.matrix(brightnessMatrix),
            child: Image.network(characterImageUrl),
          ),
        ),
      ),
    ),
  ),
)
```

### 캐릭터 position 값

| position | 화면 위치 |
|----------|---------|
| `left` | 좌측 1/4 |
| `center` | 중앙 |
| `right` | 우측 3/4 |
| `far_left` | 좌측 끝 (원거리) |
| `far_right` | 우측 끝 (원거리) |

### 다중 캐릭터 렌더링 (position_index)

`characters_on_scene` 배열의 `index` / `position_index` 값으로 Z축(레이어 순서)과 배치를 결정합니다.

```dart
// index가 낮을수록 뒤(배경에 가깝게), 높을수록 앞(전경)에 렌더링
// position_index는 AI가 자동 부여, 향후 3명+ 씬에서도 충돌 없이 배치 가능

Stack(
  children: scene.charactersOnScene
    .sorted((a, b) => a.index.compareTo(b.index))  // Z축 정렬
    .map((char) => Positioned(
      left: _calcPositionX(char.currentState.position, char.index),
      child: CharacterWidget(char: char),
    ))
    .toList(),
)
```

---

## 7. 크레딧 시스템 정리

### 코인 획득 경로

| 경로 | 코인 | 유효기간 | API |
|------|------|---------|-----|
| 매일 출석 | 50 | 24시간 | POST /auth/daily-coin |
| 광고 시청 | 20 | 24시간 | POST /auth/ad-watch |
| 전화번호 인증 | 50 | 영구 | POST /auth/phone-verify |
| 첫 콘텐츠 게시 | 100 | 영구 | 자동 지급 |
| 흥행 기대치 90점+ | 200 | 영구 | 자동 지급 |
| 보석 교환 | 50/보석 | 영구 | POST /auth/gem-to-coin |

### 코인 사용처

| 사용처 | 코인 | API |
|------|------|-----|
| 직접 텍스트 입력 | 10 | POST /game/next |

### 보석 획득 경로

| 경로 | 보석 | 가격 |
|------|------|------|
| 인앱 결제 | 1 | 1,100원 |
| 인앱 결제 | 6 | 5,500원 |
| 인앱 결제 | 30 | 22,000원 |
| 프로 구독 월정액 | 60 | 29,000원/월 |

### 보석 사용처

| 사용처 | 보석 | API |
|------|------|-----|
| 이미지 생성 | 1 | POST /image/generate |
| 코인 교환 | 1 → 50코인 | POST /auth/gem-to-coin |

### 광고 끄기 (결제 연동)

| 상품 | 만료 시각 | 비고 |
|------|---------|------|
| 1,100원 결제 | 결제 시각 + 1시간 | 중첩 불가 — 잔여 시간 무관하게 결제 시각 기준으로 재설정 |
| 5,500원 결제 | 결제 시각 + 24시간 | 중첩 불가 — 결제 시각 기준으로 재설정 |
| 22,000원 결제 | 결제 시각 + 7일 | 중첩 불가 — 결제 시각 기준으로 재설정 |

> ⚠️ 광고 끄기가 남아있는 상태에서 추가 결제 시 **연장되지 않고**, 결제 시각부터 새로 계산됩니다. 클라이언트에서 결제 전 안내 문구 표시 필요.

---

## 8. 주의사항 및 보안

### Flutter 필수 구현 사항

1. **토큰 자동 갱신**: `FirebaseAuth.instance.idTokenChanges()` 구독, 만료 전 자동 갱신
2. **401 처리**: 토큰 만료 시 자동 재발급 후 재시도
3. **402 처리**: 코인/보석 부족 → 충전 유도 UI 표시
4. **성인 콘텐츠 필터**: `is_adult_verified` false면 성인 콘텐츠 API 호출 차단
5. **세션 슬롯 관리**: 3개 초과 시 슬롯 선택 다이얼로그 필수

### API Key 노출 금지
- 백엔드 API URL 외 어떠한 서비스 키도 Flutter 앱에 포함 금지
- Firebase 설정 파일(google-services.json)은 Firebase Auth/Firestore 접근용으로만 사용

### 이미지 정책
- 모든 생성 이미지는 CDN URL로만 제공 (직접 업로드 없음)
- WebP 포맷, Firebase Hosting CDN 경유

### AI 생성물 표기
- 게임 화면 어딘가에 "AI 생성 콘텐츠" 표기 필수 (법적 요건)
- 이미지 생성 화면에 "AI 생성 이미지" 워터마크 또는 표기

---


---

## 부록 B — Firestore Security Rules

```javascript
// firestore.rules
rules_version = '2';
service cloud.firestore {
  match /databases/{database}/documents {

    // 유저 본인 문서만 읽기/쓰기 (쓰기는 백엔드만 — Admin SDK는 Rules 우회)
    match /users/{uid} {
      allow read: if request.auth.uid == uid;
      allow write: if false;  // 백엔드 Admin SDK만 기록
    }

    // 공개 콘텐츠 목록 — 전체 읽기 허용 (가벼운 필드만 존재)
    match /contents_public/{contentId} {
      allow read: if true;
      allow write: if false;  // 백엔드만 기록
    }

    // 프라이빗 콘텐츠 — 완전 차단 (백엔드 Admin SDK만 접근)
    match /contents_private/{contentId} {
      allow read: if false;
      allow write: if false;
    }

    // 게임 세션 — 본인 문서만 읽기 (쓰기는 백엔드만)
    match /gameSessions/{sessionDoc} {
      allow read: if sessionDoc.matches(request.auth.uid + '_.*');
      allow write: if false;  // 백엔드만 기록
    }

    // 거래 내역 — 완전 차단 (API 경유)
    match /transactions/{txId} {
      allow read: if false;
      allow write: if false;
    }
  }
}
```

## 부록 — Enum 값 목록

### Era (시대)
`ancient` / `medieval` / `modern` / `contemporary` / `near_future` / `future` / `80s` / `90s` / `china_three_kingdoms` / `korea_three_kingdoms`

### TimeOfDay (시간대)
`dawn` / `morning` / `afternoon` / `evening` / `midnight`

### SpecialSetting (특이점)
`magic` / `fantasy` / `apocalypse` / `real_history` / `none`

### Gender
`male` / `female` / `unknown`

### ImageStyle (화풍)
`anime` / `watercolor` / `sketch` / `realistic`

### TransactionType
`daily_coin` / `ad_watch` / `phone_verify` / `first_content` / `viral_content` / `creator_revenue` / `purchase_gem` / `gem_to_coin` / `pro_monthly_gem` / `image_gen` / `custom_text` / `image_gen_refund`

---

*문의: 백엔드팀 (이 문서는 백엔드 구현 기준으로 작성되었으며, API 변경 시 업데이트됩니다)*

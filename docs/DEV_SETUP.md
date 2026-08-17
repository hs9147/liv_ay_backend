# Liv-ay 백엔드 로컬 개발 환경 세팅 가이드

---

## 목차
1. 사전 요구사항
2. GCP / Firebase 프로젝트 초기 설정
3. 로컬 환경 설정
4. 개발 서버 실행
5. API 테스트
6. 자주 쓰는 명령어

---

## 1. 사전 요구사항

| 도구 | 버전 | 설치 |
|------|------|------|
| Python | 3.12+ | https://python.org |
| gcloud CLI | 최신 | https://cloud.google.com/sdk/docs/install |
| Firebase CLI | 최신 | `npm install -g firebase-tools` |
| Docker | 최신 | https://docker.com (선택사항) |

---

## 2. GCP / Firebase 프로젝트 초기 설정

### 2-1. GCP 프로젝트 생성

```bash
# GCP 콘솔에서 프로젝트 생성 후
gcloud auth login
gcloud config set project YOUR_PROJECT_ID

# 필수 API 활성화
gcloud services enable \
  firestore.googleapis.com \
  storage.googleapis.com \
  aiplatform.googleapis.com \
  secretmanager.googleapis.com
```

### 2-2. Firebase 인증 = ADC (서비스 계정 키 파일 없음)

Firebase Admin SDK는 **환경과 무관하게 ADC(Application Default Credentials)** 로 초기화한다
(`app/core/firebase.py`). 서비스 계정 **키 JSON은 발급하지도, 저장하지도 않는다** — 키를
만들지 않으면 유출·회수·로테이션 문제 자체가 없다.

```bash
# 로컬: 내 계정이 곧 ADC
gcloud auth application-default login
gcloud auth application-default set-quota-project YOUR_PROJECT_ID
```

운영(Cloud Run)은 `deploy.sh`/`deploy-studio.sh`가 `--service-account`로 지정한 서비스 계정이
그대로 ADC가 된다. 운영자 스크립트(`set_admin_claim.py`)도 같은 ADC를 쓴다.

### 2-3. Firestore 데이터베이스 생성

```
Firebase 콘솔 → Firestore Database → 데이터베이스 만들기
→ 프로덕션 모드 → asia-northeast3 선택
```

### 2-4. Firebase Rules + Indexes 배포

```bash
# Firebase CLI 로그인
firebase login
firebase use YOUR_PROJECT_ID

# Rules 배포
firebase deploy --only firestore:rules

# Indexes 배포 (인덱스는 빌드에 수 분 소요)
firebase deploy --only firestore:indexes
```

---

## 3. 로컬 환경 설정

### 3-1. 레포지토리 클론 및 의존성 설치

```bash
git clone https://github.com/your-org/liv-ay-backend.git
cd liv-ay-backend

# 가상환경 생성 (권장)
python3.12 -m venv .venv
source .venv/bin/activate       # macOS/Linux
# .venv\Scripts\activate        # Windows

# 의존성 설치
pip install -r requirements.txt
```

### 3-2. 환경변수 설정

```bash
cp .env.example .env
```

`.env` 파일을 열어 아래 값을 입력합니다.

```dotenv
# 필수 입력
GCP_PROJECT_ID=your-project-id
GCS_BUCKET_NAME=liv-ay-assets-your-project-id

# 이미지 생성 (개발 단계)
IMAGE_PROVIDER=replicate
REPLICATE_API_TOKEN=r8_your_token_here

# 개발 환경 설정
APP_ENV=development
DEBUG=true

# 이메일 인증 (선택 — 미설정 시 이메일 미발송, Firestore에 코드만 저장)
# chofam 메일 발송 API 키 발급: chofam 저장소 functions/API_KEYS.md 참고 (source: liv-ay)
# MAIL_API_URL=https://cho-fam.web.app/api/mail/send
# MAIL_API_KEY=your-chofam-mail-api-key
# MAIL_TEMPLATE_ID_VERIFY=d-xxxxxxxx
```

> **Firebase / Vertex AI 인증**: 둘 다 ADC를 쓴다(§2-2). 로컬에서 서버를 띄우려면
> `gcloud auth application-default login`이 선행돼야 한다.

> **Vertex AI**: `vertexai` 패키지는 `requirements.txt`에 포함되어 기본 설치되므로,
> 위 ADC 설정을 마치면 Mock이 아닌 실제 Gemini 응답을 사용합니다.
> ADC 미설정 등으로 호출이 실패하면 일부 서비스는 자동으로 Mock 응답을 반환합니다.

### 3-3. Cloud Storage 버킷 생성 (최초 1회)

```bash
gsutil mb -p YOUR_PROJECT_ID \
          -c STANDARD \
          -l asia-northeast3 \
          gs://liv-ay-assets-private

# 퍼블릭 읽기 허용 (CDN용: 고정비 20$)
gsutil iam ch allUsers:objectViewer \
  gs://liv-ay-assets-public
```

---

## 4. 개발 서버 실행

```bash
# 가상환경 활성화 확인
source .venv/bin/activate

# 서버 실행 (핫 리로드)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

정상 실행 시 출력:

```
INFO: Starting Liv-ay backend [development]
INFO: Firebase initialized with ADC (production)
INFO: Uvicorn running on http://0.0.0.0:8000
```

### Swagger UI 접속

```
http://localhost:8000/docs
```

---

## 5. API 테스트

### 5-1. Firebase ID 토큰 발급 (테스트용)

Firebase 콘솔 → Authentication → 사용자 추가 후 아래 명령으로 토큰 발급합니다.

```bash
# Firebase REST API로 테스트 토큰 발급
curl -X POST \
  "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=YOUR_WEB_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"email":"test@test.com","password":"test1234","returnSecureToken":true}' \
  | python3 -m json.tool
# → idToken 값 복사
```

> Web API Key: Firebase 콘솔 → 프로젝트 설정 → 일반 → 웹 API 키

### 5-2. 이메일 인증 테스트 (비로그인)

```bash
# 인증 코드 발송
curl -X POST http://localhost:8000/api/v1/auth/email-verify/send \
  -H "Content-Type: application/json" \
  -d '{"email": "test@example.com"}'
# → {"message": "인증 코드가 발송되었습니다.", "expires_in": 300}

# 인증 코드 검증
curl -X POST http://localhost:8000/api/v1/auth/email-verify/confirm \
  -H "Content-Type: application/json" \
  -d '{"email": "test@example.com", "code": "123456"}'
# → {"verified": true}
```

> **MAIL_API_KEY 미설정 시**: 코드는 Firestore에 정상 저장되지만 이메일은 발송되지 않습니다.
> 개발 환경에서는 Firestore `email_verifications` 컬렉션에서 직접 해시 값을 확인하거나,
> 서버 로그에 출력된 코드를 사용하세요.

### 5-3. 회원가입 테스트

```bash
TOKEN="eyJ..."  # 위에서 발급한 idToken

# 회원가입
curl -X POST http://localhost:8000/api/v1/auth/register \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"nickname": "테스터", "device_id": "test-device-001"}'
```

### 5-4. 전체 게임 플레이 흐름 테스트

```bash
# 1. 콘텐츠 생성
curl -X POST http://localhost:8000/api/v1/content \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "테스트 소설",
    "synopsis": "테스트용 짧은 소개입니다.",
    "context": "조선시대 의금부를 배경으로 한 로맨스 이야기입니다. 주인공은 억울하게 끌려온 상인이고, 상대역은 냉정한 도사입니다.",
    "characters": [{
      "external": {"name": "이준혁", "gender": "male", "age": 28},
      "internal": {
        "appearance": "날카로운 눈매",
        "body_type": "탄탄한 체형",
        "hair": "단정히 묶은 상투",
        "outfit": "검은 직령포",
        "mood": "cold",
        "physical_condition": "healthy",
        "relationships": {"주인공": "심문 대상"}
      }
    }],
    "background": {
      "era": "korea_three_kingdoms",
      "time_of_day": "midnight",
      "special": "real_history",
      "description": "달빛이 비치는 의금부 마당"
    },
    "is_adult": false
  }'

# 2. 흥행 기대치 평가 (Mock: 개발 환경에서 79점 자동 반환)
curl -X POST http://localhost:8000/api/v1/content/{content_id}/evaluate \
  -H "Authorization: Bearer $TOKEN"

# 3. 게임 시작
curl -X POST http://localhost:8000/api/v1/game/start \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"content_id": "{content_id}", "slot": 1}'

# 4. 다음 장면 (선택지 선택)
curl -X POST http://localhost:8000/api/v1/game/next \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "{session_id}",
    "content_id": "{content_id}",
    "choice_id": 1
  }'

# 5. 다음 장면 (직접 입력 — 10코인 차감)
curl -X POST http://localhost:8000/api/v1/game/next \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "{session_id}",
    "content_id": "{content_id}",
    "choice_id": 3,
    "custom_text": "저는 한양에서 온 상인이옵니다."
  }'
```

### 5-5. 이미지 생성 테스트

```bash
# 보석이 필요합니다 — 먼저 보석 지급 (개발용 직접 Firestore 수정)
# Firebase 콘솔 → Firestore → users/{uid} → credits.gem = 5

curl -X POST http://localhost:8000/api/v1/image/generate \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "content_id": "{content_id}",
    "target": "character",
    "character_id": "{character_id}",
    "style": "anime"
  }'
```

---

## 6. 자주 쓰는 명령어

```bash
# 서버 재시작 없이 코드 변경 반영 (--reload 옵션으로 자동)
uvicorn app.main:app --reload

# 특정 모듈만 테스트
python3 -c "
from app.services.user_service import UserService
print(UserService.normalize_phone('01012345678'))  # +821012345678
"

# Firestore 에뮬레이터 사용 (선택사항 — 비용 없음)
firebase emulators:start --only firestore
# 이후 .env에 추가:
# FIRESTORE_EMULATOR_HOST=localhost:8080

# Docker로 로컬 실행 (운영 환경과 동일)
docker build -t liv-ay-backend .
docker run -p 8080:8080 \
  -v $(pwd)/secrets:/app/secrets \
  -v $(pwd)/.env:/app/.env \
  liv-ay-backend

# Cloud Run 로그 확인 (운영)
gcloud run services logs read liv-ay-backend \
  --region=asia-northeast3 --limit=50

# Secret Manager 값 확인
gcloud secrets versions access latest --secret=replicate-api-token

# Firestore 인덱스 상태 확인
gcloud firestore indexes composite list
```

---

## 개발 환경 Mock 동작 정리

개발 환경(`APP_ENV=development`)에서는 외부 서비스 미연결 시 자동으로 Mock을 사용합니다.

| 서비스 | Mock 조건 | Mock 동작 |
|------|---------|---------|
| Vertex AI (게임 장면) | `vertexai` 미설치 또는 ADC 미인증 | 고정 Mock 장면 반환 |
| Vertex AI (흥행 평가) | `vertexai` 미설치 또는 ADC 미인증 | 79점 반환 (등록 가능) |
| Replicate (이미지) | `REPLICATE_API_TOKEN` 미설정 | 오류 반환 (보석 환불 처리, Placeholder 없음) |
| App Store 영수증 | `APP_ENV=development` | 항상 통과 |
| Google Play 영수증 | `APP_ENV=development` | 항상 통과 |
| 이메일 인증 | `MAIL_API_KEY` 미설정 | 코드 생성/저장은 정상, 이메일 미발송 |

> Vertex AI 실제 호출 테스트: `gcloud auth application-default login` 필요 (`vertexai`는 기본 설치됨)

---

## 7. 보드게임 발행 → 런타임 수신 흐름 로컬 구동

Unity 런타임이 발행된 게임을 실제로 받아 보려면(runtime 작업지시서 S-C·F2) **두 프로세스**가
필요하다. 발행·공개 전환은 studio-api에, 패키지 수신·평가는 **universe-api**에 있다.

app-api(`liv-ay-backend`)에는 **없다.** 상용 개시로 들어가는 단위라 universe 반복이
그 서비스를 다시 배포하게 만들지 않으려고 분리했다(분산 체제 v1.0 §5 — 판정 4/4).

### 7-1. 최소 환경 변수

`Settings`에서 **필수**는 두 개뿐이다. 이 흐름은 AI·TTS·이미지·결제를 하나도 건드리지
않으므로 나머지는 비워 둬도 된다.

```bash
# .env
GCP_PROJECT_ID=your-gcp-project-id
GCS_BUCKET_NAME=your-bucket-name.appspot.com   # 이 흐름에선 안 쓰지만 필수 필드다
APP_ENV=development
STUDIO_ALLOWED_ORIGINS=http://localhost:5173   # Studio 웹 dev 서버
```

인증은 **ADC뿐이다**(§2-2). 서비스 계정 키 JSON은 발급하지도 저장하지도 않는다.

```bash
gcloud auth application-default login
gcloud auth application-default set-quota-project YOUR_PROJECT_ID
```

### 7-2. 두 프로세스 띄우기

```bash
# ⑤ universe-api — 패키지 수신·목록·평가 (Unity·universe 앱이 붙는 쪽)
uvicorn app.entrypoints.universe_api:app --reload --port 8000

# ② studio-api — 초안 CRUD·발행·공개 전환 (Studio 웹이 붙는 쪽)
uvicorn app.entrypoints.studio_api:app --reload --port 8001
```

배포 단위가 나뉘어 있으므로 **한 프로세스로는 이 흐름이 완성되지 않는다.** app-api
(`app.main:app`)는 이 흐름에 등장하지 않는다 — VN 앱·재화·결제가 거기 있고, universe 앱도
상점·지갑을 쓸 때는 그쪽을 직접 부른다.

### 7-3. Pro 게이트 — 여기서 제일 많이 막힌다

studio 라우트는 전부 Pro 게이트를 지난다(A-1). **custom claim이 아니라 Firestore 사용자
문서를 본다** — `users/{uid}.subscription.plan`이 `"pro"`여야 한다. 발행·공개 전환은
`require_pro`라 만료되지 않은 것까지 요구한다.

```
users/{uid}
  subscription: { plan: "pro" }        # expires_at 없으면 만료 없음으로 본다
```

Firebase 콘솔에서 직접 넣어도 되고 스크립트로 넣어도 된다. 이 값이 없으면 저장은커녕
목록 조회부터 403 `STUDIO_PRO_REQUIRED`가 난다.

### 7-4. Studio 웹을 로컬 studio-api로 붙이기

```bash
# liv_ay_studio/.env
VITE_STUDIO_API_URL=http://localhost:8001
VITE_FIREBASE_API_KEY=...        # 로그인용 (웹 API 키)
VITE_FIREBASE_AUTH_DOMAIN=...
VITE_FIREBASE_PROJECT_ID=...
```

`APP_ENV`가 production이 아니면 studio-api CORS가 localhost를 정규식으로 허용한다.

에디터에서 게임을 하나 저장 → **발행** → **게임 섹션에 공개**. 발행만으로는 남이 못 받는다.
발행 뒤 목록에 `v1 발행됨`, 공개 뒤 `공개됨`이 뜨는지로 확인한다.

### 7-5. Unity에 넘길 값

```
BaseUrl   http://localhost:8000        ← universe-api. 경로(/api/v1/...)는 런타임이 붙인다
GameId    bg_xxxxxxxxxxxx              ← Studio 목록/주소창에서 확인
AuthToken <Firebase ID 토큰>            ← §5-1의 identitytoolkit REST로 발급
Version   0                            ← 최신. 특정 버전을 받으려면 그 번호
```

- **에디터에서만 `localhost`가 통한다.** 실기기에 올리면 개발 PC의 LAN IP로 바꿔야 하고,
  iOS는 ATS 때문에 평문 http가 기본 차단이다.
- ID 토큰은 **1시간짜리**다. 인스펙터에 적어 두고 오래 쓰면 401이 난다 — 만료를 의심하라.

### 7-6. 거절 경로 확인 (F2)

정상 흐름보다 이쪽이 중요하다. 세 경우가 **서로 다른 이유로, 즉시** 나와야 한다.

| 넣는 값 | 서버 응답 | 화면에 기대하는 것 |
|---|---|---|
| 없는 `GameId` | 404 `STUDIO_BOARDGAME_NOT_PUBLISHED` | 게임 없이 사유 한 줄 |
| 공개 전환 안 한 남의 게임 | 404 (존재도 알려주지 않는다) | 위와 같되 사유가 구분될 것 |
| `AuthToken` 비움 | 401 | 인증 실패임이 드러날 것 |

지금은 셋 다 30초 뒤 `timeout waiting for game`으로 도착한다 — 그게 F2가 고칠 대상이다.

### 7-7. 배포된 백엔드를 쓸 경우 (현재 이쪽이 기본)

로컬 두 프로세스 대신 배포본을 쓴다. 각 `deploy-*.sh`가 `--service-account`로 지정한
서비스 계정이 그대로 ADC가 된다 — 여기서도 키 파일은 없다.

| 배포 단위 | Cloud Run 서비스 | 쓰는 쪽 |
|---|---|---|
| ① app-api | `liv-ay-backend` | VN 앱, 재화·결제 (universe도 상점은 여기) |
| ② studio-api | `liv-ay-studio-api` | Studio 웹 `VITE_STUDIO_API_URL` |
| ⑤ universe-api | `liv-ay-universe-api` | **Unity `NetworkBoot.BaseUrl`**, universe 앱 열람 |
| ⑥ world-api | `liv-ay-world-api` | **liv_ay_world Unity 앱** `EventReportDriver.BaseUrl` (이벤트 보고·세계 레지스트리) |

전부 us-central1.

URL은 배포 스크립트가 마지막에 찍는다. 나중에 다시 찾으려면:

```bash
gcloud run services describe liv-ay-universe-api --region=us-central1 --format='value(status.url)'
gcloud run services describe liv-ay-studio-api   --region=us-central1 --format='value(status.url)'
gcloud run services describe liv-ay-world-api    --region=us-central1 --format='value(status.url)'
gcloud run services describe liv-ay-backend      --region=us-central1 --format='value(status.url)'
```

**배포본에 이 흐름의 코드가 실제로 올라갔는지부터 확인한다.** 배포가 끝났다는 것과 새
라우트가 그 안에 있다는 것은 다른 말이다.

```bash
APP=$(gcloud run services describe liv-ay-universe-api --region=us-central1 --format='value(status.url)')

curl -s "$APP/health"                       # {"status":"healthy"}
curl -s -o /dev/null -w '%{http_code}\n' "$APP/api/v1/boardgames"        # 401 (403이어도 됨)
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TOKEN" "$APP/api/v1/boardgames"
```

마지막 줄이 **200**이면 새 라우트가 올라간 것이다(목록이 비어 `[]`여도 200이다).
**404면 배포본이 이 코드보다 낡은 것**이므로 재배포부터 해야 한다 — 그 상태로 Unity를
붙이면 "게임이 안 뜬다"의 원인이 하나 더 늘어난다.

나머지(§7-3 Pro 게이트, §7-5 Unity 값, §7-6 거절 경로)는 로컬과 동일하다. `BaseUrl`만
배포된 universe-api URL로 바꾼다. 실기기에서도 되는 것은 이쪽뿐이다 — 배포본은 https라
iOS ATS에도 걸리지 않는다.

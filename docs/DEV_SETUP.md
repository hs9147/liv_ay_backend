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

### 2-2. Firebase 프로젝트 연결

```bash
# Firebase 콘솔 → 프로젝트 설정 → 서비스 계정
# → 새 비공개 키 생성 → JSON 다운로드

mkdir -p secrets
mv ~/Downloads/your-service-account.json secrets/serviceAccountKey.json
```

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
FIREBASE_CREDENTIAL_PATH=./secrets/serviceAccountKey.json

# 이미지 생성 (개발 단계)
IMAGE_PROVIDER=replicate
REPLICATE_API_TOKEN=r8_your_token_here

# 개발 환경 설정
APP_ENV=development
DEBUG=true

# 이메일 인증 (선택 — 미설정 시 이메일 미발송, Firestore에 코드만 저장)
# chofam 메일 발송 API 키 발급: chofam 저장소 functions/API_KEYS.md 참고 (source: liv-ay)
# MAIL_API_URL=https://chofam-home.web.app/api/mail/send
# MAIL_API_KEY=your-chofam-mail-api-key
# MAIL_TEMPLATE_ID_VERIFY=d-xxxxxxxx
```

> **Firebase / ADC**: `app/core/firebase.py`는 환경에 관계없이 항상 ADC(Application Default
> Credentials)로 초기화합니다. `secrets/serviceAccountKey.json`(`FIREBASE_CREDENTIAL_PATH`)은
> 현재 사용되지 않으므로, 로컬에서 서버를 띄우려면 아래 ADC 설정이 필수입니다.

```bash
# ADC 설정 (Firebase / Vertex AI 로컬 인증용 — 필수)
gcloud auth application-default login
gcloud auth application-default set-quota-project YOUR_PROJECT_ID
```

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

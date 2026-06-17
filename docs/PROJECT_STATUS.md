# Liv-ay Backend — 프로젝트 현황 문서

> 작성일: 2026-06-10  
> 버전: v2.94  
> 브랜치: `claude/dialog-choice-flow-check-on5n38`

---

## 1. 프로젝트 개요

**Liv-ay**는 비주얼 노벨 게임 플랫폼이다. 창작자가 설정문(Context)을 작성하면 AI가 구조를 추출하고, 플레이어는 AI가 생성한 장면 속에서 선택지를 고르며 스토리를 진행한다.

### 기술 스택

| 레이어 | 기술 |
|--------|------|
| 웹 프레임워크 | FastAPI 0.115 + Uvicorn |
| 데이터 검증 | Pydantic v2 |
| 인증 | Firebase Auth (Firebase Admin SDK) |
| 주 데이터베이스 | Firestore |
| AI 엔진 | Vertex AI Gemini (google-cloud-aiplatform 1.67) |
| 벡터 저장소 | Supabase pgvector |
| 파일 저장소 | Google Cloud Storage |
| 이미지 생성 | Replicate / FAL / HuggingFace (라우팅 선택) |
| 배포 | Cloud Run (cloudbuild.yaml / Dockerfile) |
| 런타임 | Python 3.11+ |

---

## 2. 아키텍처 — 시스템 구조

```
Flutter 클라이언트
       │
       ▼
FastAPI (Cloud Run)
       │
  ┌────┴────────────────────────────────┐
  │                                     │
Firestore                          Vertex AI (Gemini)
  │                                     │
  ├── users                        ─ 장면 생성
  ├── contents_public/private       ─ 콘텐츠 구조 추출
  ├── gameSessions                  ─ 힌트 / 요약
  ├── multiInstances                ─ AI 일치율 판단 (v2.31)
  ├── transactions
  ├── cashouts
  ├── reports
  └── shop_items / signup_logs

       │
  Supabase pgvector (rag_chunks)    ←─ 사건 임베딩 인덱스
  Google Cloud Storage              ←─ context_storage_url (긴 설정문)
```

---

## 3. API 엔드포인트 전체 목록

**Base URL**: `/api/v1`

### 3.1 인증 (`/auth`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/auth/register` | Firebase 가입 후 Firestore 프로필 생성 |
| GET | `/auth/me` | 내 프로필 조회 |
| POST | `/auth/phone-verify` | 전화번호 인증 + 5보석 지급 (기기/번호 첫 계정만) |
| POST | `/auth/daily-coin` | 매일 50코인 (24시간 1회) |
| POST | `/auth/ad-watch` | 광고 시청 20코인 (하루 3회) |
| POST | `/auth/gem-to-coin` | 보석→코인 교환 (1보석=50코인) |
| PATCH | `/auth/nickname` | 닉네임 변경 (30일 1회) |
| POST | `/auth/adult-verify` | 성인 인증 플래그 설정 |
| POST | `/auth/nsfw-filter` | NSFW 표시 여부 설정 (성인 인증 필요) |
| PATCH | `/auth/language` | UI/게임 언어 설정 |
| POST | `/auth/fcm-token` | FCM 푸시 토큰 등록 |
| POST | `/auth/withdraw` | 탈퇴 요청 (24시간 보류) |
| DELETE | `/auth/withdraw` | 탈퇴 취소 |
| GET | `/auth/creator-status` | 크리에이터 등급 현황 및 승급 진행도 |
| POST | `/auth/claim-monthly-gem` | PRO 구독 월정액 60보석 수령 |
| GET | `/auth/usage` | 오늘 AI 사용량 조회 (등급별 한도) |
| POST | `/auth/email-verify/send` | 이메일 인증 코드 발송 (비로그인) |
| POST | `/auth/email-verify/confirm` | 이메일 인증 코드 검증 (비로그인) |

### 3.2 콘텐츠 (`/content`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/content/extract-structure` | Context → 캐릭터/관계/사건 AI 추출 (429 rate limit) |
| POST | `/content/extract-structure-stream` | 위와 동일 (SSE 스트리밍) |
| GET | `/content/search/trending` | 트렌딩 검색어 |
| GET | `/content/authors/trending` | 트렌딩 작가 목록 |
| GET | `/content/list` | 콘텐츠 목록 (페이지네이션, 키워드 검색, 성인 필터) |
| GET | `/content/me/list` | 내 콘텐츠 목록 (미공개 포함) |
| POST | `/content/draft` | 콘텐츠 임시저장 (`status=draft`, 미완성 데이터 허용) |
| GET | `/content/me/{content_id}` | 내 콘텐츠 상세 (편집용) |
| GET | `/content/{content_id}` | 콘텐츠 상세 (게임 시작용) |
| POST | `/content` | 콘텐츠 생성 + RAG 백그라운드 인덱싱 |
| PATCH | `/content/{content_id}` | 콘텐츠 수정 (퍼블리시 전만) |
| POST | `/content/{content_id}/duplicate` | 콘텐츠 복제 |
| DELETE | `/content/{content_id}` | 콘텐츠 삭제 |
| POST | `/content/{content_id}/evaluate` | 흥행 기대치 AI 평가 (60점+ 공개 가능) |
| POST | `/content/{content_id}/register` | 비공개 등록 (status=registered) |
| POST | `/content/{content_id}/publish` | 수동 퍼블리시 |
| POST | `/content/{content_id}/unpublish` | 작품등록(비공개)으로 전환 |
| POST | `/content/rate` | 별점 평가 (1~5점) |
| POST | `/content/{content_id}/share` | 공유 기록 |
| POST | `/content/{content_id}/report` | 신고 |
| POST | `/content/{content_id}/characters/merge` | 캐릭터 병합 |
| POST | `/content/generate/cover` | 표지 이미지 생성 (1보석) |

### 3.3 게임 (`/game`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/game/sessions` | 세션 목록 |
| DELETE | `/game/sessions/{content_id}` | 세션 삭제 |
| POST | `/game/start` | 게임 시작 (슬롯 최대 3개, PRO 10개) |
| POST | `/game/next` | 다음 장면 생성 (2코인, 커스텀 10코인) |
| POST | `/game/chat/{character_id}` | 1:1 캐릭터 채팅 |
| POST | `/game/hint` | 선택지 힌트 (1코인) |
| POST | `/game/end` | 게임 종료 + 원작 일치율 계산 |
| POST | `/game/rate` | 별점 평가 |
| POST | `/game/generate/image` | 장면 이미지 생성 (2보석) |
| POST | `/game/generate/video` | 장면 동영상 생성 (10보석) |

### 3.4 멀티플레이 (`/multi`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/multi/room/create` | 룸 생성 |
| GET | `/multi/room/content/{content_id}` | 콘텐츠별 공개 룸 목록 |
| GET | `/multi/room/{instance_id}` | 룸 정보 |
| POST | `/multi/room/join/code/{room_code}` | 코드로 룸 입장 |
| POST | `/multi/room/{instance_id}/join` | ID로 룸 입장 |
| POST | `/multi/room/{instance_id}/start` | 게임 시작 |
| GET | `/multi/room/{instance_id}/stream` | SSE 스트림 (Firestore 실시간 변경) |
| POST | `/multi/{instance_id}/party/create` | 파티 생성 |
| POST | `/multi/{instance_id}/party/{party_id}/join` | 파티 참가 요청 |
| POST | `/multi/{instance_id}/party/{party_id}/leave` | 파티 탈퇴 |
| POST | `/multi/{instance_id}/party/{party_id}/solo` | 솔로 모드 토글 |
| POST | `/multi/{instance_id}/party/{party_id}/character` | 캐릭터 선택 |
| POST | `/multi/{instance_id}/party/{party_id}/vote/expel/{target_uid}` | 추방 투표 제안 |
| POST | `/multi/{instance_id}/party/{party_id}/vote/{vote_id}` | 투표 응답 |
| POST | `/multi/{instance_id}/party/{party_id}/next` | 행동 제출 |
| POST | `/multi/{instance_id}/party/{party_id}/timeout` | 타임아웃 처리 |
| POST | `/multi/{instance_id}/party/{party_id}/chat` | 파티 채팅 |
| GET | `/multi/{instance_id}/party/{party_id}/chat` | 채팅 조회 |
| POST | `/multi/{instance_id}/dm` | DM 전송 |
| GET | `/multi/{instance_id}/dm/{target_uid}` | DM 조회 |

### 3.5 크레딧/결제 (`/credit`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/credit/products` | 인앱 결제 상품 목록 |
| POST | `/credit/purchase` | 인앱 결제 처리 (보석/구독) |
| POST | `/credit/cash-purchase` | PRO 전용: 수익 캐시로 보석/코인 구매 |
| GET | `/credit/transactions` | 거래 내역 |
| GET | `/credit/revenue` | 크리에이터 수익 요약 |
| POST | `/credit/cashout` | 현금화 신청 |

### 3.6 상점 (`/shop`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/shop/items` | 상점 아이템 목록 (카테고리 필터) |
| POST | `/shop/purchase` | 아이템 구매 (보석 차감) |

### 3.7 이미지 (`/image`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/image/generate` | 이미지 생성 (Replicate/FAL/HuggingFace) |
| GET | `/image/styles` | 지원 스타일 목록 |

### 3.8 오디오 (`/audio`)

| 메서드 | 경로 | 설명 |
|--------|------|------|
| (audio 관련 엔드포인트) | | TTS/BGM 처리 |

### 3.9 관리자 (`/admin`) — 인증: get_admin_user

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/admin/budget` | 일일 AI 예산 현황 |
| GET | `/admin/usage/{uid}` | 유저별 사용량 |
| GET | `/admin/my-usage` | 관리자 본인 사용량 |
| POST | `/admin/content/{content_id}/hide` | 콘텐츠 강제 비공개 |
| PATCH | `/admin/reports/{report_id}` | 신고 처리 |
| GET | `/admin/trust/suspicious` | 신뢰 점수 낮은 가입 목록 |
| POST | `/admin/trust/{uid}/restore` | 보상 자격 수동 복원 |
| GET | `/admin/trust/{uid}` | 유저 신뢰 점수 조회 |
| POST | `/admin/execute-withdrawals` | 탈퇴 보류 계정 일괄 실행 (Scheduler) |
| POST | `/admin/rotate-daily-stats` | 일일 통계 롤오버 + 트렌딩 갱신 (Scheduler) |

---

## 4. Firestore 컬렉션 구조

### users
```
uid (doc)
├── nickname, email, device_id, phone_number
├── coin_balance, gem_balance
├── subscription_plan: "free" | "pro"
├── creator_grade: {grade: "player" | "pro_creator"}
├── is_reward_eligible, is_adult_verified, is_withdrawn
├── fcm_token, fcm_token_updated_at
├── withdraw_requested_at
├── daily_coin_claimed_at, ad_watch_count_today, ad_watch_reset_at
└── owned_items/ (서브컬렉션)
    └── {item_id}: {item_id, purchased_at}
    owned_catalog_items/ (서브컬렉션)
    └── {catalog_item_id}: {catalog_item_id, purchased_at}
```

### contents_public
```
{content_id} (doc)
├── content_id, author_uid, title, synopsis, thumbnail_url
├── status: draft | saved | registered | published
├── eval_score, avg_rating, rating_count, play_count, unique_user_count
├── is_published, is_adult, is_hidden, is_featured, is_trending
├── featured_until, trending_until
├── max_players, created_at, updated_at
└── (context_storage_url 없음 — private만)
```

### contents_private
```
{content_id} (doc)
├── context_storage_url  ← GCS 저장 URL (v2.3~)
├── characters: [Character]
├── character_ids: [str]
├── background: Background
├── initial_relations: [CharacterRelationship (4축)]
├── events: [Event (triggers 구조체)]  ← v2.31~
├── eval_detail, revenue_rate
├── audio_settings
└── 게임 모드: max_players, game_mode, turn_time_limit, ...
```

### gameSessions
```
{uid}_{content_id} (doc)
├── session_id, uid, content_id, slot
├── players: [uid]  ← array_contains 쿼리용
├── layer2: Layer2State
│   ├── char_states: {character_id: {emotion, relationships, purpose, values, revealed_secrets}}
│   ├── world_state: {current_time, current_place, events, active/finished/possible_event_ids}
│   ├── choices_history: [{turn, situation, user_action}]
│   ├── turn_count, unlocked_characters
│   └── consecutive: {last_type, count, risk_modifier, change_modifier}
├── current_scene: GameScene
└── updated_at
```

### multiInstances
```
{instance_id} (doc)
├── content_id, status, room_code
├── room_players: {uid: {nickname, ...}}
└── parties: {party_id: PartyState}
    ├── layer2: Layer2State
    ├── players: {uid: {character_id, ...}}
    └── current_scene, pending_actions, votes, ...
```

### transactions
```
{tx_id} (doc)
├── uid, currency (coin|gem), amount, balance_after
├── tx_type: TransactionType
├── expires_at (코인 유효기간)
└── created_at
```

### 기타 컬렉션
- `cashouts`: 현금화 신청 내역
- `reports`: 콘텐츠 신고
- `shop_items`: 상점 아이템 (bgm_set / sfx_set / ui_set)
- `signup_logs`: 가입 신뢰 점수 로그
- `rag_chunks`: Supabase (pgvector) — Firestore 아님

### email_verifications
```
{sha256(email)[:20]} (doc)
├── code_hash: str (SHA-256)
├── attempts: int (검증 시도 횟수, 최대 5)
├── created_at: datetime (TTL 5분)
└── send_times: [float] (발송 타임스탬프, rate limit용)
```

### email_verify_ip_limits
```
{sha256(ip)[:20]} (doc)
└── send_times: [float] (IP별 발송 타임스탬프, 시간당 30회)
```

---

## 5. 크레딧 시스템

### 통화 종류

| 통화 | 획득 | 소비 |
|------|------|------|
| 코인 (coin) | 출석(50), 광고(20), 전화인증(50), 첫 콘텐츠(100), 바이럴(200), 수익 분배 | 장면 생성(2), 커스텀(10), 힌트(1) |
| 보석 (gem) | 인앱 결제, PRO 캐시 구매 | 이미지(2), 영상(10), 상점 아이템, 보석→코인 교환 |

### 코인 유효기간

| 출처 | 유효기간 |
|------|--------|
| 일일 출석 | 24시간 |
| 광고 시청 | 24시간 |
| 전화번호 인증 / 첫 콘텐츠 / 바이럴 / 수익 / 보석 교환 | 영구 |

### 보상 자격 (`is_reward_eligible`)
- 기기 + 전화번호 기준으로 첫 계정에만 출석 외 보상 지급
- 어비징 방지: TrustScoreService가 가입 시 IP/기기/시간 패턴 분석

### 크리에이터 수익 정산
- `revenue_rate`: 콘텐츠당 수익 비율 (기본 5%)
- PRO 크리에이터만 현금화 신청 가능
- 최소 10,000 코인, 원천징수 3.3%, 영업일 3~5일 지급
- 14일 내 신규 수익만 현금화 가능

---

## 6. 게임 엔진 — 핵심 서비스

### 6.1 StoryManager (`story_manager.py`)

**역할**: Layer2State 관리 — 캐릭터 상태, 세계 상태, 사건 진행 단계

**주요 메서드**:

| 메서드 | 설명 |
|--------|------|
| `init_char_states(characters, relationships)` | 게임 시작 시 캐릭터 상태 초기화 |
| `init_world_state(events)` | 세계 상태 초기화. `possible_event_ids = [events[0].event_id]` |
| `compute_possible_events(events, world_state, char_states, unlocked)` | 서버사이드 AND 조건으로 가능한 사건 계산 |
| `update_consecutive(layer2, choice_type)` | 연속 선택 보정 계수 갱신 |
| `apply_state_changes(layer2, state_changes, events)` | AI 반환 state_changes → Layer2 반영 + possible_event_ids 재계산 |
| `calculate_match_rate(layer2, content_private)` | 게임 종료 시 원작 일치율 계산 |

**감정 초기값**: 희=50, 노=0, 애=0, 락=50  
**관계 초기값**: 호의=0, 악의=0, 신뢰=0, 두려움=0

### 6.2 RagService (`rag_service.py`)

**역할**: 사건 임베딩 인덱싱 + 씬 생성 시 관련 사건 청크 제공

| 메서드 | 설명 |
|--------|------|
| `index_content(content_id, priv_data)` | 사건 → 청크 텍스트 → Vertex AI 임베딩 → Supabase 저장 |
| `compute_event_weights(possible_event_ids, events, world_state, char_states)` | AI 일치율 0.0–1.0 판단 → 가중치 청크 목록 반환 |

**임베딩 모델**: `text-multilingual-embedding-002`  
**가중치 규칙**: 임계값 0.2 이상, 총합 1.0 이하, priority 순

### 6.3 ContextBuilder (`context_builder.py`)

**역할**: 3-Layer 프롬프트 조립

| 레이어 | 내용 |
|--------|------|
| Layer 1 (system) | 세계관 + 캐릭터 카드 + 인물관계 + 사건 목록 |
| Layer 2 (user) | 현재 상태: 시간/위치/이력/사건단계/캐릭터 감정·관계/연속선택 보정 |
| Layer 3 (user, 끝) | 유저 선택지 텍스트 |

**RAG 모드**: `rag_chunks` 제공 시 해당 사건만 표시, 없으면 전체 사건.

### 6.4 VertexAIService (`vertex_ai_service.py`)

**모델**: `VERTEX_AI_MODEL` 환경변수 (Gemini)  
**호출 방식**: `asyncio.get_event_loop().run_in_executor` (동기 SDK를 비동기로 래핑)

| 메서드 | 설명 |
|--------|------|
| `generate_scene(system, user)` | 게임 장면 생성 (JSON 파싱 + choices clamp) |
| `generate_chat_reply(system, message)` | 1:1 캐릭터 채팅 |
| `generate_hint(system, user)` | 선택지 힌트 |
| `generate_summary(prompt)` | 단계 요약 (500자) |

**선택지 값 범위**:
- `conservative`: estimated_change 5–10, estimated_risk 5–10
- `progressive`: estimated_change 15–20, estimated_risk 15–30

### 6.5 ContentStructureExtractService (`content_structure_extract_service.py`)

**역할**: 창작자의 Context 텍스트를 AI로 분석하여 캐릭터/관계/사건 구조 추출

**Vertex AI 설정**: temperature=0.35, response_mime_type="application/json"  
**정규화**: `_normalize_triggers()` — stat/relation 유효성 검증, stage clamp 0–6

---

## 7. 사건 트리거 시스템 (v2.31)

### 판단 주체 분류

| 조건 | 판단 | 필드 |
|------|------|------|
| 다른 사건 단계 | 서버 | `triggers.event_stages` |
| 캐릭터 감정/신체 상태 | 서버 | `triggers.character_states` |
| 캐릭터 관계 수치 | 서버 | `triggers.character_relations` |
| 필수/금지 캐릭터 | 서버 | `triggers.required_characters` / `forbidden_characters` |
| 선행 사건 결과 단문 | AI | `triggers.event_results` |
| 캐릭터 위치 | AI | `triggers.character_locations` |
| 발생 시간대 | AI | `triggers.current_time` |

**조건 논리**: AND (모두 충족해야 통과)  
**초기 가능 사건**: `events[0]` (도입부 사건 1개)  
**재계산 시점**: `apply_state_changes()` 내 stage 변경 시 자동

---

## 8. 멀티플레이 시스템

### 모드

| 모드 | 설명 |
|------|------|
| SYNC (턴제) | 전원 입력 후 AI 일괄 처리 |
| ASYNC (실시간) | 제출 순서대로 즉시 처리 |

### 구조

- **Room**: 콘텐츠 단위 게임 공간 (최대 10명)
- **Party**: Room 안의 소그룹 (1~5명)
- **SSE 스트림**: Firestore on_snapshot → StreamingResponse로 실시간 전달
- **투표**: 추방 투표 (과반수 찬성 시 강제 퇴장)
- **채팅**: 파티 채팅 + 1:1 DM

---

## 9. 콘텐츠 생명주기

```
작성 (Context)
    │
    ▼
extract-structure (AI 추출) → 편집 → draft (임시저장)
    │
    ▼
create (저장: status=saved) → RAG 인덱싱 (백그라운드)
    │
    ▼
evaluate (60점+ status=registered, 비공개 등록)
    │
    ▼
publish (status=published, 작품공개) → 플레이어 접근 가능
    │
    ▼
unpublish (status=registered, 비공개 등록) → 수정 가능
```

### 평가 기준
- 60점 이상: 퍼블리시 가능
- 90점 이상: 기대작 (is_featured 자동 설정)
- 평가 항목: 독창성, 몰입도, 캐릭터 매력, 상호작용성

---

## 10. 환경변수 목록

| 변수명 | 필수 | 설명 |
|--------|------|------|
| `GCP_PROJECT_ID` | ✅ | Google Cloud 프로젝트 ID |
| `GCS_BUCKET_NAME` | ✅ | Cloud Storage 버킷 (Context 저장용) |
| `VERTEX_AI_MODEL` | ✅ | Gemini 모델 ID |
| `VERTEX_AI_LOCATION` | ✅ | Vertex AI 리전 |
| `SUPABASE_URL` | ✅ | pgvector 엔드포인트 |
| `SUPABASE_KEY` | ✅ | Supabase API 키 |
| `FIREBASE_CREDENTIAL_PATH` | — | 로컬 개발용 (Cloud Run은 ADC) |
| `GCP_REGION` | — | 기본값: asia-northeast3 |
| `APP_ENV` | — | production / development |
| `ALLOWED_ORIGINS` | — | CORS 허용 Origin |
| `IMAGE_PROVIDER` | — | replicate / fal / local |
| `REPLICATE_API_TOKEN` | — | 이미지 생성 |
| `FAL_API_KEY` | — | 이미지 생성 |
| `SMTP_HOST` | — | 이메일 인증 SMTP 서버 |
| `SMTP_PORT` | — | SMTP 포트 (기본 587) |
| `SMTP_USER` | — | SMTP 인증 사용자 |
| `SMTP_PASSWORD` | — | SMTP 인증 비밀번호 |
| `SMTP_FROM` | — | 발신 이메일 주소 (기본 noreply@liv-ay.com) |
| `UPSTASH_REDIS_URL` | — | Scene Cache (미구현) |

---

## 11. Firestore 인덱스

| 컬렉션 | 인덱스 필드 | 용도 |
|--------|------------|------|
| contents_public | is_published + is_hidden + is_adult + created_at | 목록 조회 |
| contents_public | is_published + is_hidden + is_featured + featured_until | 기대작 목록 |
| contents_public | is_published + is_hidden + is_trending + trending_until | 트렌딩 |
| contents_public | author_uid + created_at | 내 콘텐츠 |
| users | device_id + is_withdrawn | 어비징 탐지 |
| users | phone_number + is_withdrawn | 전화번호 중복 |
| gameSessions | uid + updated_at | 세션 목록 (레거시, players로 대체됨) |
| transactions | uid + currency + created_at | 거래 내역 |
| cashouts | uid + status | 정산 조회 |
| reports | status + created_at | 신고 처리 |
| signup_logs | ip_subnet + created_at | 신뢰 점수 |
| multiInstances | content_id + status + created_at | 룸 목록 |
| messages | type + party_id + sent_at | 파티 채팅 |
| messages | type + sender_uid + target_uid + sent_at | DM |

---

## 12. 배포

### Cloud Run (자동 빌드)

`cloudbuild.yaml` — Cloud Build로 컨테이너 빌드 후 Cloud Run 배포.

```dockerfile
# Dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
```

### Cloud Scheduler 연동

| Job | 경로 | 주기 |
|-----|------|------|
| 탈퇴 처리 | `POST /admin/execute-withdrawals` | 매시간 |
| 통계 롤오버 | `POST /admin/rotate-daily-stats` | 매일 자정 |

---

## 13. 테스트

```
tests/
├── unit/
│   ├── test_credit_engine.py    — 코인/보석 입출금 로직
│   └── test_monitor_service.py  — 사용량 모니터
├── integration/
│   └── test_game_service.py     — 게임 서비스 통합
└── test_v16_flows.py            — v1.6 플로우 통합
```

**실행**: `pytest` (Firestore mock: `tests/conftest.py`)

---

## 14. 현재 개발 버전 이력

| 버전 | 주요 내용 |
|------|----------|
| v1.x | 기본 게임 루프, 크레딧, 콘텐츠 CRUD |
| v1.9x | 멀티플레이 옵션 확장 (최대 10명, 실시간 제한시간) |
| v2.0 | 멀티플레이 Room/Party 시스템, SSE 스트림, 투표/채팅 |
| v2.1 | GCS context 분리, RAG publish 연동, 14일 정산 룰 |
| v2.3 | RAG 사건 ID 중심 재설계, context GCS 저장, 직접 계산 제거 |
| v2.31 | 구조화 EventTriggers, 서버사이드 possible_event_ids, AI 가중치 RAG, 관계 4축 |
| **v2.94** | **characters_on_scene 기반 [등장인물]/트리거 정합화, 목적 중복 제거, onstage_characters 1회성 스냅샷화** |

---

## 15. 알려진 미결 사항

| 항목 | 우선도 | 메모 |
|------|--------|------|
| 성인 인증 외부 연동 (PASS/NICE) | P2 백로그 | 현재 플래그만 설정 |
| 비추적 stat (stress/madness 등) 트리거 조건 | P3 | Layer2에 추가 필요 시 |
| Scene Cache (Upstash Redis) | P3 | SCENE_CACHE_TTL_SECONDS=3600 상수 존재하나 미구현 |
| `/game/generate/video` 실제 구현 | — | 라우터는 존재, ImageGenService._generate_video 확인 필요 |
| `gameSessions` uid 필드 인덱스 | — | players array 쿼리로 전환 완료, uid 인덱스는 레거시 |

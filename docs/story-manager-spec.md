# AI Story Manager — 전체 요구사항 & 구현 명세

> 브랜치: `claude/ai-story-manager-5JH38`  
> 최종 업데이트: 2026-05-12

---

## 1. 원작 요구사항

### 1.1 역할 정의

| 항목 | 내용 |
|------|------|
| AI 역할 | 스토리텔링 오케스트라의 **마에스트로 지휘자** |
| 유저 역할 | **항상 주인공**, 절대 다른 인물로 교체 불가 |
| 원작 해석 | 확정된 시계열이 아닌, **동일 상황에서 발생 가능성이 높은 사건들의 조합** |

### 1.2 진행 플로우 (6단계)

```
1. 전체 콘텐츠 → RAG 인덱싱 (백그라운드 비동기)
2. 첫 장면 + RAG 검색 → 초기 상태 설정
3. 장면 묘사 / 캐릭터 묘사 / 대화 / 선택지 생성
4. 유저 응답 → 상태 변화 적용 + 간접 결과 묘사
5. 이전 장면/캐릭터/대화/유저 응답 → 컨텍스트에 추가
6. 3번으로 반복
```

### 1.3 선택지 규칙

| 선택지 | 변화(estimated_change) | 리스크(estimated_risk) |
|--------|----------------------|---------------------|
| 보수적 (conservative) | 5–10 | 5–10% |
| 진보적 (progressive)  | 15–20 | 15–30% |
| 직접 입력 (custom)   | — (10코인 차감) | — |

**항상 3개** 제공 (보수 1 + 진보 1 + 직접입력 1)  
서버 사이드에서 `_parse_scene` 실행 후 자동 클램핑으로 범위 보장.

### 1.4 연속 선택 보정

| 패턴 | 효과 | 한계 |
|------|------|------|
| 보수적 연속 | `risk_modifier × 1.5` per turn | 최대 3.0배 → 리스크 최대 30% |
| 진보적 연속 | `change_modifier × 0.85` per turn | 최솟값 0.34 → 변화 ≈ 5 |
| 타입 전환 / custom | 모두 1.0으로 리셋 | — |

> `15 × 0.34 ≈ 5.1` → 진보적 연속 선택 시 변화량 최솟값 5 충족

### 1.5 상태(State) 정의

```
감정: 희/노/애/락 각 0–100 (초기값 50)
관계: 인물 간 호의 0–100 (초기값 50), 악의 0–100 (초기값 0)
사건 진행: 0 ~ progress_max (정수)
사건 플래그: bool (완료 여부, true이면 재발생 불가)
```

### 1.6 힌트 시스템

- 5코인 → 선택지 결과를 **간접·암시적**으로 1문장 제공
- 직접 결과/수치 언급 금지
- 힌트 생성 실패 시 코인 전액 환불

### 1.7 게임 종료 (원작 일치율)

```
일치율 = 핵심 사건 진행률(70%) + 캐릭터 활성도(30%)

핵심 사건 진행률 = 완료된 key_event 수 / 전체 key_event 수 × 100
캐릭터 활성도   = 감정 편차(중립 50 기준) + 관계 활성도 평균
```

---

## 2. 시스템 아키텍처

```
┌─────────────────────────────────────────────────────────┐
│                    Flutter Client                        │
│  ┌──────────┐  ┌──────────────┐  ┌──────────────────┐  │
│  │ Home /   │  │ Gameplay     │  │ UGC Creation     │  │
│  │ Session  │  │ Screen       │  │ Screen           │  │
│  │ Screen   │  │ (Firestore   │  │ (캐릭터/관계/사건  │  │
│  └──────────┘  │  Stream)     │  │  슬라이더 입력)   │  │
│                └──────────────┘  └──────────────────┘  │
│  Riverpod State Management                              │
└───────────────────┬─────────────────────────────────────┘
                    │ REST API (Dio)
┌───────────────────▼─────────────────────────────────────┐
│                 FastAPI Backend                          │
│                                                         │
│  ┌────────────┐  ┌────────────┐  ┌────────────────────┐ │
│  │ GameService │  │ContentSvc  │  │ CreditEngine       │ │
│  │            │  │            │  │ (코인/보석 원장)    │ │
│  │ StoryMgr   │  │ EvalService│  └────────────────────┘ │
│  │ ContextBld │  │            │                         │
│  │ RagService │  │            │  ┌────────────────────┐ │
│  └─────┬──────┘  └─────┬──────┘  │ MonitorService      │ │
│        │               │         │ (Rate Limiting)     │ │
│        ▼               ▼         └────────────────────┘ │
│  ┌────────────────────────────┐                         │
│  │     VertexAIService        │                         │
│  │  Gemini gemini-1.5-flash   │                         │
│  │  text-multilingual-emb-002 │                         │
│  │  max_output_tokens: 2048   │                         │
│  └────────────────────────────┘                         │
└───────────────────┬─────────────────────────────────────┘
                    │
┌───────────────────▼─────────────────────────────────────┐
│                  Firestore                              │
│  contents_public   contents_private   gameSessions      │
│  users             transactions       ratings           │
│  reports           plays              rag_chunks        │
└─────────────────────────────────────────────────────────┘
```

### 2.1 RAG 파이프라인 (구현 완료)

콘텐츠 생성/수정 시 **백그라운드 비동기**로 RAG 인덱싱 수행.  
게임 장면 생성 시 현재 상황을 쿼리로 사용해 관련 청크를 검색, 컨텍스트 토큰을 절약.

**임베딩 모델:** `text-multilingual-embedding-002` (한국어 지원 멀티링괐)

**청크 구조:**

| 청크 타입 | 저장 내용 | 검색 포함 여부 |
|-----------|-----------|---------------|
| `world_intro` | 세계관 첫 800자 | 항상 포함 |
| `world_detail_N` | 세계관 이후 800자 단위 분할 | 코사인 유사도 검색 |
| `char_{id}` | 캐릭터 외형/성격/내면/비밀 | 코사인 유사도 검색 |
| `event_{id}` | 사건 설명/트리거 힌트 | 코사인 유사도 검색; 완료 사건 제외 |

**검색 파라미터:** `TOP_K=6`, `SIM_THRESHOLD=0.68`, 코사인 유사도 in-memory 계산

**폴백:** RAG 실패 시 `None` 반환 → `context_builder`가 풀 컨텍스트 모드 유지

**트리거:**
- `POST /content` → 생성 후 BackgroundTasks로 인덱싱
- `PATCH /content/{id}` → `context` 또는 `events` 변경 시 재인덱싱

---

## 3. 데이터 모델

### 3.1 Firestore 컬렉션 구조

```
contents_public/{contentId}
  content_id, author_uid, title, synopsis
  eval_score, avg_rating, rating_count, play_count
  is_published, is_adult, is_hidden, is_featured, is_trending
  featured_until, trending_until, created_at, updated_at

contents_private/{contentId}
  content_id, author_uid, context
  characters: [ { character_id, external{}, internal{} } ]
  initial_relations: [ { char_a, char_b, favor(0-100), hostility(0-100) } ]
  events: [ { event_id, name, description, trigger_hint,
              progress_max, is_key_event } ]
  background: { era, time_of_day, special, description }
  eval_detail: { total, originality, immersion, character_appeal,
                 interactivity, evaluated_at, next_eval_allowed_at }

rag_chunks/{contentId}
  chunks: [
    {
      chunk_id: str,           # "world_intro" | "world_detail_N" | "char_{id}" | "event_{id}"
      type: str,               # "world" | "character" | "event"
      text: str,               # 임베딩된 원문 텍스트
      embedding: list[float],  # text-multilingual-embedding-002 벡터
      event_id: str | None,    # type=="event"일 때만 사용
      char_id: str | None,     # type=="character"일 때만 사용
    }
  ]
  indexed_at: datetime

gameSessions/{uid}_{contentId}
  session_id, uid, content_id, slot
  current_scene: GameScene (Flutter Stream 구독 대상)
  layer2_state: Layer2State
  updated_at

users/{uid}
  credits: { coin: int, gem: int }
  is_adult_verified: bool

transactions/{txId}
  type, currency, amount, balance_after
  content_id, created_at
```

### 3.2 인물관계 (CharacterRelationship)

```python
class CharacterRelationship(BaseModel):
    char_a: str = ""          # 주체 이름
    char_b: str = ""          # 대상 이름 (순서 의미 있음)
    affection: int = Field(default=0, ge=0, le=100) # 호의
    hostility: int = Field(default=0, ge=0, le=100) # 악의
    trust: int = Field(default=0, ge=0, le=100)     # 신뢰
    fear: int = Field(default=0, ge=0, le=100)      # 두려움
```

> 호의·악의·신뢰·두려움은 **각각 독립적** — 사랑-증오(love-hate) 관계 등 복합 감정 표현 가능  
> 기본값: 모두 0  
> 게임 시작 시 `init_char_states`가 이 값으로 초기 상태 설정

### 3.3 3-Layer 컨텍스트 구조

```
Layer 1 (System Prompt)
├── SYSTEM_PROMPT (역할/규칙/JSON 형식)
├── 세계관 설정 (RAG 모드: 검색된 world 청크 / 풀 컨텍스트 모드: context 전체)
├── 배경 (era, time_of_day, special)
├── 등장인물 (character_id, external, internal, secrets) — 항상 전체 포함
├── 인물관계 (char_a ↔ char_b: 호의=N, 악의=N)
└── 사건 목록 (RAG 모드: 검색된 관련 사건만 / 풀 컨텍스트 모드: 전체)
    └── 완료 사건(event_flags==True)은 RAG 후보에서 항상 제외

Layer 2 (User Message — 현재 상태)
├── 위치, 시간, 진행 턴
├── 최근 5턴 선택 이력
├── 등장인물 현재 상태
│   └── { 감정: {희/노/애/락}, 관계: {캐릭터: {호의/악의}},
│          목적, 가치관, 드러난비밀 }
├── 사건 진행 현황
└── 연속 선택 보정값

Layer 3 (User Action)
└── 유저 행동/대사 또는 선택지 텍스트
```

### 3.4 GameScene (Firestore 스트림 문서)

```python
class GameScene:
    scene_id: str
    status: SceneStatus          # ready | processing | error
    situation: str               # 장면 상황 묘사
    characters_on_scene: list    # 등장 캐릭터 + 위치/감정/이미지
    dialogue: str                # 복수 캐릭터 대사 전체
    choices: list[Choice]        # 3개 선택지 (서버에서 범위 클램핑 완료)
    outcome_description: str     # 이전 행동 간접 결과 묘사
    ai_understood: str           # AI의 유저 행동 해석 요약
    # state_changes는 여기 포함되지 않음 (보안)
```

> `state_changes`는 Firestore 저장 전 분리 →  
> `reveal_secret` 등 숨겨진 정보가 Flutter 스트림에 노출되지 않음

### 3.5 Layer2State (세션 진행 상태)

```python
# char_states 키는 항상 character_id (이름 아님). 콘텐츠 데이터(트리거·initial_relations 등)는
# 캐릭터 이름 기반이므로 build_name_to_id()/build_id_to_name()으로 경계에서 변환한다.
char_states = {
  "character_id": {
    "is_protagonist": bool,
    "goals": str,
    "plans": str,
    "location": {"region": str, "place": str},
    "emotion": {"희": 0-100, "노": 0-100, "애": 0-100, "락": 0-100},
    "energy": {"체력": 0-100, "이성": 0-100, "의지": 0-100},      # 0:고갈 ~ 100:충만 (초기 100)
    "impairment": {"부상": 0-100, "스트레스": 0-100, "피로": 0-100},  # 0:없음 ~ 100:심각 (초기 0)
    "relationships": {
      # "호칭"은 키의 캐릭터가 다른캐릭터_id를 부르는 호칭. 최초값은 그/그녀(성별 기반),
      # AI가 relationship_delta로 이름 공개·관계 변화에 따라 갱신
      "다른캐릭터_id": {"호의": 0-100, "악의": 0-100, "신뢰": 0-100, "두려움": 0-100, "호칭": str}
    },
    "revealed_secrets": list[str]
  }
}

# 사건은 0~6단계(미발생~종료)로 진행되며, possible_event_ids는 트리거 조건 충족 시
# 서버 사이드(compute_possible_events)에서 자동 계산된다.
world_state = {
  "current_time": {"year": str, "date": str, "day_of_week": str, "time_period": str},
  "current_site": {"region": str, "place": str},
  "events": {
    "evt_id": {"stage": float(0~6), "stage_summary": str, "similarity": float}
  },
  "active_event_ids": list[str],
  "finished_event_ids": list[str],
  "possible_event_ids": list[str],
}

# 연속 선택 보정은 party_states[uid].consecutive에 저장된다 (멀티 세션 대응)
consecutive = {
  "last_type": "conservative" | "progressive" | None,
  "count": int,
  "risk_modifier": float,    # 보수: 1.5배 누적, cap 3.0
  "change_modifier": float   # 진보: 0.85배 감소, floor 0.34
}
```

---

## 4. 서비스 레이어 상세

### 4.1 StoryManager

| 메서드 | 역할 |
|--------|------|
| `init_char_states(characters, initial_relations)` | 감정 50·관계 호의50/악의0 초기화, initial_relations로 쌍별 초기값 적용 |
| `init_world_state(events)` | 사건 progress/flag를 0/False로 초기화 |
| `update_consecutive(layer2, choice_type)` | 연속 선택 보정값 계산 및 업데이트 |
| `apply_state_changes(layer2, state_changes)` | AI 반환 delta → 감정/관계/사건 상태 반영 |
| `calculate_match_rate(layer2, content_private)` | 게임 종료 시 원작 일치율 계산 |

**`apply_state_changes` relationship_delta 형식:**

```json
"relationship_delta": {
  "주인공이름": {"호의": 10, "악의": -5},
  "다른캐릭터": {"호의": -3, "악의": 8}
}
```

**일치율 계산 공식:**

```
핵심 사건 진행률 = 완료된 key_event 수 / 전체 key_event 수 × 100

감정 활성도 = avg(|emotion[k] - 50| × 2) per character    # 중립 50 편차
관계 활성도 = avg(|호의 - 50| + 악의) per relationship     # 중립에서 벗어남
캐릭터 활성도 = avg(감정 활성도, 관계 활성도) per character

일치율 = 핵심 사건 진행률 × 0.7 + 캐릭터 활성도 × 0.3
```

### 4.2 ContextBuilder

| 메서드 | 역할 |
|--------|------|
| `build_game_prompt(rag_chunks=None, ...)` | Layer1+2+3 → (system, user_msg) 튜플 반환; rag_chunks가 None이면 풀 컨텍스트 |
| `build_hint_prompt(choice, layer2, context)` | 힌트 생성용 프롬프트 |
| `build_chat_prompt(character, context, message, layer2)` | 1:1 캐릭터 채팅 프롬프트 |

**RAG 모드 동작:**
- `world_text` = `world` 타입 청크 텍스트 결합
- `events_to_use` = `event` 타입 청크에 포함된 event_id만 필터링 (없으면 전체 폴백)
- 캐릭터는 RAG 여부와 무관하게 항상 전체 포함
- 사건 섹션 헤더: RAG 모드 `[사건 (관련 사건만 표시)]`, 풀 모드 `[사건 목록 (발생 가능한 이야기 사건들)]`

### 4.3 RagService

```python
EMBEDDING_MODEL = "text-multilingual-embedding-002"
WORLD_CHUNK_SIZE = 800   # 세계관 분할 단위 (chars)
TOP_K = 6                # 검색 반환 최대 청크 수
SIM_THRESHOLD = 0.68     # 코사인 유사도 최소 임계값
```

| 메서드 | 역할 |
|--------|------|
| `index_content(content_id, priv_data)` | 청크 생성 → 임베딩 → `rag_chunks/{content_id}` 저장 |
| `retrieve_relevant(content_id, query_text, top_k, completed_event_ids)` | 쿼리 임베딩 → 코사인 유사도 계산 → 상위 K개 반환; 실패 시 `None` |

**청크 생성 규칙:**
- `world_intro`: 세계관 첫 `WORLD_CHUNK_SIZE`자 → 항상 검색 결과에 포함
- `world_detail_N`: 이후 800자 단위 분할
- `char_{id}`: `외형: ... 성격: ... 내면: ... 비밀: ...` 형식
- `event_{id}`: `사건: {name}\n설명: {description}\n트리거: {trigger_hint}` 형식

**완료 사건 처리:** `completed_event_ids`에 포함된 event_id는 유사도 계산 대상에서 제외

### 4.4 VertexAIService — 선택지 클램핑

`_parse_scene()`이 AI 응답을 파싱한 후, 선택지 타입별 수치 범위를 강제 클램핑:

```python
_CHOICE_RANGES = {
    "conservative": {"estimated_change": (5, 10), "estimated_risk": (5, 10)},
    "progressive":  {"estimated_change": (15, 20), "estimated_risk": (15, 30)},
}
```

AI가 범위 밖 값을 반환하더라도 서버에서 보정되므로, 스펙 1.3의 변화/리스크 범위가 클라이언트에 항상 보장됨.

### 4.5 GameService 핵심 플로우

```
start_game()
  ├── _load_content()                       # pub + priv 로드
  ├── story_manager.init_char_states()      # initial_relations 포함
  ├── story_manager.init_world_state()
  ├── Firestore.set(session_doc)            # 세션 생성
  └── _generate_scene()                    # 첫 장면 AI 생성

next_scene()
  ├── 코인 차감 (custom_text: 10코인)
  ├── _generate_scene()
  │    ├── rag_service.retrieve_relevant()  # 현재 상황 쿼리로 청크 검색
  │    ├── context_builder.build_game_prompt(rag_chunks=...)
  │    ├── ai_service.generate_scene()       # Gemini 호출
  │    ├── _parse_scene() → 선택지 범위 클램핑
  │    ├── state_changes = scene_data.pop() # ← 보안: 스트림 분리
  │    └── Firestore.update(current_scene)  # state_changes 제외
  ├── story_manager.apply_state_changes()
  ├── story_manager.update_consecutive()
  └── Firestore.update(layer2_state)

request_hint()
  ├── 5코인 선차감
  ├── build_hint_prompt() → ai_service.generate_hint()
  └── 실패 시 HINT_REFUND 환불
```

**RAG 쿼리 구성 (`_generate_scene`):**
```python
query_parts = [choice_text, layer2_state.get("location", ""),
               (layer2_state.get("choices_history") or [{}])[-1].get("situation", "")]
query_text = " ".join(filter(None, query_parts)) or "게임 시작"

completed_event_ids = {
    eid for eid, done
    in layer2_state.get("world_state", {}).get("event_flags", {}).items()
    if done
}
```

### 4.6 ContentService

| 메서드 | 핵심 동작 |
|--------|----------|
| `create_content()` | contents_public + contents_private 동시 생성; initial_relations/events priv에 저장 |
| `update_content()` | title/synopsis/context/is_adult/initial_relations/events 선택적 수정 |
| `get_content_detail()` | characters + initial_relations + events 포함 반환 |
| `evaluate_content()` | Vertex AI로 독창성/몰입도/캐릭터매력/상호작용성 채점 (60+: 등록, 90+: 기대작) |
| `publish_content()` | eval_score ≥ 60 조건 검증 후 수동 퍼블리시 |

---

## 5. API 엔드포인트 요약

### Game

| Method | Path | 설명 | 비용 |
|--------|------|------|------|
| POST | `/game/start` | 게임 시작/이어하기 | — |
| POST | `/game/next` | 다음 장면 (선택지/직접입력) | custom: 10코인 |
| POST | `/game/hint` | 선택지 힌트 | 5코인 |
| POST | `/game/end` | 게임 종료 + 일치율 | — |
| GET | `/game/sessions` | 세션 목록 (슬롯 3개) | — |
| POST | `/game/chat/{char_id}` | 1:1 캐릭터 채팅 | — |
| POST | `/game/scene/generate-image` | 장면 이미지 생성 | 2보석 |
| POST | `/game/scene/generate-video` | 장면 영상 생성 | 7보석 |

### Content

| Method | Path | 설명 |
|--------|------|------|
| GET | `/content/list` | 공개 콘텐츠 목록 (검색/필터) |
| GET | `/content/{id}` | 상세 조회 (characters + relationships + events 포함) |
| POST | `/content` | 콘텐츠 생성 (RAG 인덱싱 백그라운드 트리거) |
| PATCH | `/content/{id}` | 수정 (퍼블리시 전); context/events 변경 시 RAG 재인덱싱 |
| DELETE | `/content/{id}` | 삭제 (soft-delete) |
| POST | `/content/{id}/evaluate` | AI 흥행 기대치 평가 |
| POST | `/content/{id}/publish` | 수동 퍼블리시 |
| GET | `/content/me/list` | 내 콘텐츠 목록 |

---

## 6. 프론트엔드 화면 구조

### 6.1 GameplayScreen

```
4층 레이어 Stack:
  Layer 1: 배경 이미지 (backgroundImageUrl)
  Layer 2: 캐릭터 이미지 (AnimatedAlign + 감정별 컬러 필터)
  Layer 3: 텍스트 박스
    - situation (상황 묘사)
    - outcomeDescription (이전 행동 간접 결과, amber 색상)
    - dialogue (복수 캐릭터 대사 전체 렌더링)
    - choices (보수/진보/직접입력 3개, 서버에서 범위 클램핑 완료)
    - 직접입력 TextField
  Layer 4: AI 로딩 오버레이 (processing 상태)
  좌상단: 이미지(2💎) / 영상(7💎) 생성 버튼
  우상단: 종료 버튼 → 원작 일치율 다이얼로그
```

**Firestore 실시간 스트림:**
- `gameSessions/{uid}_{contentId}` 문서 구독
- `current_scene.status`가 `processing` → 로딩 오버레이 표시
- Optimistic UI: API 응답 즉시 임시 렌더링, Firestore 반영 시 동기화
- `WidgetsBindingObserver`: 앱 라이프사이클에 따라 스트림 pause/resume

**캐릭터 이름 로드:**
- `initState`에서 `getContentDetail()` 호출 → `_charIdToName: Map<String, String>` 빌드
- 1:1 채팅 피커에서 character_id 대신 이름 표시
- `CharacterChatScreen` AppBar에 `characterName` 파라미터로 전달

**캐릭터 감정 → 시각 효과:**

| mood | 효과 |
|------|------|
| angry | 적색 필터, 위로 이동 |
| sad / gloomy | 어두운 필터, 아래로 이동 |
| surprised | 1.15배 확대, 위로 이동 |
| suspicious | 미세 회전, 어두운 필터 |
| shy | 미세 역회전, 분홍 필터 |

### 6.2 UGCCreationScreen

```
입력 섹션:
  1. 콘텐츠 제목
  2. 시놉시스 (최소 20자)
  3. 세계관/설정 Context (최소 50자)
  4. 캐릭터 카드 (최대 5명)
     - 이름 / 성격 / 말투 / 외형 묘사
     - AI 캐릭터 이미지 생성 버튼 (1보석)
  5. 인물관계 카드
     - 캐릭터A / 캐릭터B 이름
     - 호의 슬라이더 (0-100, 보라색)
     - 악의 슬라이더 (0-100, 빨간색)
  6. 사건 카드
     - 사건명 / 설명 / 트리거 힌트
     - 진행 단계 슬라이더 (1-10)
     - 핵심 사건 토글 (일치율 계산 포함)

액션:
  - 자동 임시저장 (SharedPreferences, 2초 디바운스)
  - AI 흥행 기대치 평가 → 점수 카드 표시
  - 60점 이상: 퍼블리시 버튼 활성화
  - 90점 이상: 기대작 배지
```

---

## 7. TransactionType (코인/보석 원장)

| 타입 | 방향 | 금액 |
|------|------|------|
| `daily_coin` | 수입 | 50코인 |
| `ad_watch` | 수입 | 20코인 |
| `custom_text` | 지출 | 10코인 |
| `hint` | 지출 | 5코인 |
| `image_gen` | 지출 | 1보석 |
| `hint_refund` | 환불 | 5코인 |
| `custom_text_refund` | 환불 | 10코인 |
| `image_gen_refund` | 환불 | 1보석 |

---

## 8. 이번 세션 수정 이력

### 8.1 Backend (hs9147/liv_ay_backend)

#### commit `834fedd` — 초기 코드 리뷰 수정 (6개 파일)

| 파일 | 심각도 | 내용 |
|------|--------|------|
| `app/models/transaction.py` | P1 | `HINT`, `HINT_REFUND` TransactionType 추가 (기존에 누락) |
| `app/models/game.py` | P2 | Layer2State 주석 수정 (emotion/relationships 타입 명확화) |
| `app/services/story_manager.py` | P1 | `RISK_MODIFIER_CAP` 2.0→3.0, `CHANGE_MODIFIER_FLOOR` 0.25→0.34; 일치율 가중치 변경(이벤트 70%+캐릭터 30%); 일치율 역설 수정(중립 = 낙은 점수); 오타 수정 |
| `app/services/vertex_ai_service.py` | P1 | `max_output_tokens` 1024→2048 (JSON 잘림 방지) |
| `app/services/game_service.py` | **P0** | `state_changes` Firestore 저장 전 분리 (reveal_secret 스트림 노출 차단); 힌트 TransactionType CUSTOM_TEXT→HINT 수정 |
| `app/services/content_service.py` | **P0** | `create_content`: initial_relations/events priv_data에 저장 (누락으로 모든 게임에 관계/사건 없던 버그) |

#### commit `e0bd36d` — content detail 응답 수정

| 파일 | 내용 |
|------|------|
| `app/services/content_service.py` | `get_content_detail` 응답에 `initial_relations`, `events` 포함 (편집 모드 복원 가능) |

#### commit `6e3b795` — 관계 모델 호의/악의 전환 (4개 파일)

| 파일 | 내용 |
|------|------|
| `app/models/content.py` | `CharacterRelationship`: `relation_type`+`description` → `favor(0-100)` + `hostility(0-100)` |
| `app/services/story_manager.py` | `init_char_states(characters, initial_relations)` — 관계 초기값 `{"호의":50,"악의":0}`; `apply_state_changes` — relationship_delta dict 형식 처리; `calculate_match_rate` — 호의 편차 + 악의값으로 활성도 계산 |
| `app/services/context_builder.py` | SYSTEM_PROMPT 관계 형식 업데이트; 인물관계 섹션 `호의=N, 악의=N` 포맷; Layer2 상태 표시 업데이트 |
| `app/services/game_service.py` | `init_char_states`에 `initial_relations` 전달 |

#### commit `7da0c37` — ContentUpdateRequest 확장 + Layer2State 주석 수정

| 파일 | 내용 |
|------|------|
| `app/models/game.py` | `Layer2State` relationships 타입 주석을 `{"호의": int, "악의": int}` 구조로 수정 |
| `app/models/content.py` | `ContentUpdateRequest`에 `initial_relations`, `events` Optional 필드 추가 |
| `app/services/content_service.py` | `update_content()`: initial_relations/events 변경 지원 |

#### commit `070da22` — RAG 서비스 신규 생성

| 파일 | 내용 |
|------|------|
| `app/services/rag_service.py` | `_cosine()`, `_embed()`, `_build_chunks()`, `RagService` 클래스 (메서드: `index_content`, `retrieve_relevant`) |

#### commit `873bca2` — ContextBuilder RAG 지원 추가

| 파일 | 내용 |
|------|------|
| `app/services/context_builder.py` | `build_game_prompt(rag_chunks=None)` 파라미터 추가; RAG 모드 world/event 필터링; 사건 섹션 헤더 분기 |

#### commit `6f21ace` — GameService RAG 연동 + content.py BackgroundTasks

| 파일 | 내용 |
|------|------|
| `app/services/game_service.py` | `RagService` 임포트 및 인스턴스화; `_generate_scene()`에서 RAG 쿼리 후 `rag_chunks` 전달 |
| `app/routes/content.py` | `create_content` / `update_content` 엔드포인트엔 `BackgroundTasks` 추가; context/events 변경 시 RAG 재인덱싱 |

#### commit `c024c86` — 선택지 값 클램핑 + story_manager 오타 수정

| 파일 | 내용 |
|------|------|
| `app/services/vertex_ai_service.py` | `_CHOICE_RANGES` 상수 추가; `_parse_scene()`에서 conservative/progressive 타입별 estimated_change/estimated_risk 클램핑 적용 |
| `app/services/story_manager.py` | 아로 관련 도구메시지 오타 수정: "흐러갔네요", "뛰어나요", "벗어날수록" 등; 독스트링 "캐릭터이름"/"캐릭터명" 타입 수정 |

### 8.2 Frontend (hs9147/liv_ay_frontend)

#### commit `fc4e744` — 게임플레이 대화 렌더링 수정

| 파일 | 내용 |
|------|------|
| `lib/screens/gameplay_screen.dart` | `dialogue.first`→ `dialogue` (복수 캐릭터 대사 전체); `choices != null` → `choices.isNotEmpty` |

#### commit `39a1b47` — UGC 편집 모드 수정 + 오타 수정

| 파일 | 내용 |
|------|------|
| `lib/screens/ugc_creation_screen.dart` | `_loadExistingContent`: initial_relations/events 파싱 추가; `시녹프시스`→`시놉시스`; `외형 묵사`→`외형 묘사`; `며입도`→`몰입도` |

#### commit `d39a9fc` — 관계 입력 UI 호의/악의 슬라이더로 전환

| 파일 | 내용 |
|------|------|
| `lib/screens/ugc_creation_screen.dart` | `_RelationshipInput`: `relationType`/`description` → `favor:int`/`hostility:int`; `_buildRelationshipCard`: 텍스트 필드→이중 슬라이더(호의=보라/악의=빨강); `_buildRelationshipsPayload`/`_loadExistingContent` 신규 구조 반영 |

#### commit `c02ef96` — 캐릭터 채팅 이름 표시 수정

| 파일 | 내용 |
|------|------|
| `lib/screens/character_chat_screen.dart` | `characterName` Optional 파라미터 추가; AppBar title을 `characterName ?? characterId`로 표시 |
| `lib/screens/gameplay_screen.dart` | `_charIdToName` 맵 추가; `_loadCharacterNames()`: `getContentDetail()` → character_id→name 맵 빌드; 채팅 피커에 이름 표시; `CharacterChatScreen` 생성 시 `characterName` 전달 |

---

## 9. 알려진 제약 및 향후 과제

### 9.1 아키텍처 갭

| 항목 | 현황 | 개선 방향 |
|------|------|----------|
| RAG 벡터 저장소 | 임베딩 벡터를 Firestore 문서에 저장 (대규모 비효율) | 콘텐츠 수백 개 이상 시 Vertex AI Vector Search로 전환 고려 |

### 9.2 게임 상태

| 항목 | 현황 |
|------|------|
| `GameStartRequest.force_new` | 기본값 `True` (항상 새 게임). 이어하기 시 `force_new=false` 전달 필요 — `home_screen.dart` `_resumeGame`에서 `forceNew: false` 정상 전달 확인됨 |

---

## 10. AI JSON 응답 형식 (전체)

```json
{
  "situation": "현재 장면 묘사 (50~150자)",
  "characters_on_scene": [
    {
      "character_id": "char_001",
      "index": 0,
      "current_state": {
        "mood": "suspicious",
        "outfit": "검은 코트",
        "appearance": "헝클어진 머리, 지친 표정",
        "position": "center",
        "position_index": 0
      },
      "image_url": null
    }
  ],
  "dialogue": "캐릭터이름: 캐릭터들간의 대화",
  "choices": [
    {"id": 1, "text": "선택지", "is_custom": false,
     "choice_type": "conservative", "estimated_change": 7, "estimated_risk": 8},
    {"id": 2, "text": "선택지", "is_custom": false,
     "choice_type": "progressive", "estimated_change": 16, "estimated_risk": 20},
    {"id": 3, "text": "직접 입력", "is_custom": true, "choice_type": "custom"}
  ],
  "state_changes": {
    "char_states": {
      "캐릭터이름": {
        "emotion_delta": {"희": 5, "노": -2, "애": 0, "락": 3},
        "relationship_delta": {
          "주인공이름": {"호의": 10, "악의": -5},
          "다른캐릭터": {"호의": -3, "악의": 8}
        },
        "purpose": null,
        "values": null,
        "reveal_secret": null
      }
    },
    "event_updates": {
      "evt_001": {"progress_delta": 1, "completed": false}
    },
    "current_time": "새벽 3시",
    "current_place": "도시 근교 항구"
  },
  "outcome_description": "이전 행동 결과 간접 묘사 (첫 장면이면 null)",
  "ai_understood": "AI가 이해한 유저 행동 요약"
}
```

> `state_changes`는 게임 서버에서 처리 후 Firestore에 저장되지 않음 (클라이언트 스트림 미노출)

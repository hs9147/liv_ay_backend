# Liv-ay 백엔드 핸드오버 문서 — v1.3 ~ v1.6

> **브랜치:** `claude/add-media-generation-IWldn`
> **작성일:** 2026-05-17
> **커버 범위:** v1.3 씬 미디어 생성 → v1.4 unlocked_characters → v1.5 캐릭터 모델 재설계 + 티어 제한 → v1.6 이벤트 단계 시스템 + Supabase RAG + 디버그 모드

---

## v1.3 — 씬 미디어 생성 (Scene Media Generation)

### 변경 파일

| 파일 | 내용 |
|---|---|
| `app/core/config.py` | 스타일별 이미지 모델 env, 영상 provider/model env 추가 |
| `app/models/transaction.py` | `SCENE_IMAGE_GEN`, `SCENE_VIDEO_GEN`, `SCENE_IMAGE_REFUND`, `SCENE_VIDEO_REFUND` 트랜잭션 타입 추가 |
| `app/routes/game.py` | `POST /game/generate/image`, `POST /game/generate/video` 라우트 경로 수정 (기존 `/game/scene/generate-*` → `/game/generate/*`) |
| `app/routes/media.py` | `DELETE /media/{id}` 젬 환불 제거, GCS blob 삭제 추가 |
| `app/services/image_gen_service.py` | `_generate_image()`, `_generate_video()` 실제 구현. 스타일별 모델 선택, Firebase Storage 저장, Firestore media_library 메타데이터 기록, 젬 차감/실패 시 환불 |
| `storage.lifecycle.json` | GCS media/ prefix 24시간 자동 삭제 lifecycle 규칙 |

### 신규 환경변수

```
IMAGE_MODEL_ANIME=cagliostrolab/animagine-xl-3.1
IMAGE_MODEL_WATERCOLOR=stabilityai/stable-diffusion-xl-base-1.0
IMAGE_MODEL_SKETCH=runwayml/stable-diffusion-v1-5
IMAGE_MODEL_REALISTIC=SG161222/Realistic_Vision_V5.1_noVAE
VIDEO_PROVIDER=replicate  # or: fal
VIDEO_MODEL=anotherjesse/zeroscope-v2-xl
```

### 비용 정책

- 이미지 생성: **2💎**
- 영상 생성: **10💎**
- 삭제 시 환불 없음 (v1.3부터)
- Firebase Storage `media/` prefix → GCS Lifecycle 24시간 후 자동 삭제

---

## v1.4 — unlocked_characters 응답 추가

### 변경 파일

| 파일 | 내용 |
|---|---|
| `app/services/game_service.py` | `start_game()` 및 `next_scene()` 반환 dict에 `unlocked_characters` 키 추가 |

### API 응답 변경

`POST /game/start` 및 `POST /game/next` 응답에 추가:

```json
{
  "session_id": "...",
  "first_scene": { ... },
  "unlocked_characters": ["캐릭터A", "캐릭터B"]
}
```

---

## v1.5 — 캐릭터 모델 재설계 + 티어 제한

### 모델 변경 (`app/models/content.py`)

#### 캐릭터 구조 3분할

| 이전 | v1.5 |
|---|---|
| `CharacterVariable` | `CharacterBehavioral` (목표/계획/가치관/욕망/트라우마 등) |
| `CharacterAction` | `CharacterDynamic` (위치/의상/감정·정신·신체 수치 필드) |
| `CharacterStatic` | `CharacterStatic` (face/skin_tone/atmosphere 필드 추가) |

`CharacterDynamic` 수치 필드:

```python
joy: int = 50         # 기쁨
anger: int = 0        # 분노
sadness: int = 0      # 슬픔
pleasure: int = 50    # 쾌감
stress: int = 0
madness: int = 0
lethargy: int = 0
stamina: int = 100
fatigue: int = 0
injury: int = 0
```

#### 인물관계 필드 변경

```python
# 이전
favor: int   # -100~100
credity: int

# v1.5
affection: int  # 0~100, 중립=50
hostility: int  # 0~100
trust: int      # 0~100
fear: int       # 0~100
```

#### 이벤트 모델 변경

```python
# trigger: Any → trigger_hint: str  (이전 trigger 타입 미정의 버그 수정)
trigger_hint: str = ""
```

### 티어 제한 (`app/services/content_service.py`)

`_get_tier_limits(plan, grade)` — 콘텐츠 생성 시 적용:

| 티어 | 창작 슬롯 | context 최대 길이 | 캐릭터 수 | 이벤트 수 |
|---|---|---|---|---|
| Free | 3 | 9,000 | 3 | 9 |
| Pro | 3 | 9,000 | 3 | 9 |
| Creator | 3 | 9,000 | 3 | 9 |
| Pro Creator | 10 | 100,000 | 10 | 100 |

### 세이브 슬롯 제한 (`app/services/game_service.py`)

`_get_save_slot_limit(plan)`:

| 티어 | 세이브 슬롯 |
|---|---|
| Free / Creator | 3 |
| Pro / Pro Creator | 10 |

### 하위 호환성

- `context_builder.py`, `story_manager.py`, `image_gen_service.py`, `content_eval_service.py`
- 이전 `external/internal` 형식 → 신규 `static/behavioral/dynamic` 형식 모두 읽기 지원
- `content_structure_extract_service.py`: `isProCreator()` 깨진 호출 제거, 프롬프트 + `_normalize()` 신규 포맷으로 업데이트

---

## v1.6 — 이벤트 단계 시스템 + Supabase RAG + 디버그 모드

### 이벤트 모델 변경 (`app/models/content.py`)

```python
# 제거된 필드
progress_max, flag, result, similarity  # 완전 삭제

# 추가된 필드
priority: int = Field(default=1, ge=0, le=3)
# 0=선택, 1=보통, 2=중요, 3=핵심 (원작 일치율 계산에 priority>=2 사용)

required_characters: list[str] = Field(default_factory=list)
# 이 사건에 반드시 등장해야 하는 캐릭터 이름 목록
```

### 이벤트 단계 시스템 (고정 0-6)

```
0=미시작, 1=도입, 2=전개, 3=위기, 4=절정, 5=결말, 6=종료
```

이전의 가변 `progress_max` 방식 완전 제거. 모든 사건은 동일한 0-6 단계를 따름.

### Layer2State.world_state 구조 변경 (`app/models/game.py`)

```python
# 이전
world_state = {
    "current_time": "오전",  # string
    "event_flags": {"evt_001": True},
    "event_progress": {"evt_001": 3},
    ...
}

# v1.6
world_state = {
    "current_time": {  # 구조화된 시간
        "year": "1925년",
        "date": "10월 31일",
        "day_of_week": "토요일",
        "time_period": "오후"
    },
    "current_place": "런던 저택",
    "events": {
        "evt_001": {
            "stage": 2,           # 현재 단계 0-6
            "stage_summaries": [  # 단계 전환 시 AI가 생성한 요약
                "기이한 소문이 퍼지기 시작했다..."
            ],
            "result_summary": "",
            "similarity": 0.0
        }
    },
    "active_event_ids": ["evt_001"],
    "finished_event_ids": [],
    "possible_event_ids": ["evt_002"]
}
```

하위 호환성: `context_builder.py`, `game_service.py`는 이전 `event_progress/event_flags` 형식을 읽어 신규 형식으로 변환.

### StoryManager 변경 (`app/services/story_manager.py`)

**`apply_state_changes()` 반환값 변경:**

```python
# 이전: None 반환
# v1.6: list[tuple[str, int, int]] 반환 — [(event_id, prev_stage, new_stage)]
stage_advances = story_manager.apply_state_changes(layer2, state_changes)
```

**AI가 반환하는 `state_changes` 포맷:**

```json
{
  "char_states": {
    "character_id": {
      "emotion_delta": {"희": 10, "노": -5, "애": 0, "락": 5},
      "relationship_delta": {
        "다른캐릭터_id": {"호의": 10, "악의": -5}
      }
    }
  },
  "event_updates": {
    "evt_001": { "stage_delta": 1 }
  },
  "possible_event_ids": ["evt_002"],
  "current_time": {"year": "1925년", "date": "10월 31일", "day_of_week": "토요일", "time_period": "오후"},
  "current_place": "런던 저택"
}
```

**`calculate_match_rate()` 기준 변경:**

- 핵심 사건: `priority >= 2`
- 달성 조건: `stage >= 5` (결말 또는 종료)

### 단계 전환 요약 생성 (`app/services/game_service.py`)

`next_scene()` 내부: `apply_state_changes()` 후 단계 전환이 감지되면 동기 AI 호출로 요약 생성:

```python
stage_advances = story_manager.apply_state_changes(layer2, state_changes)
for event_id, prev_stage, curr_stage in stage_advances:
    summary = await self._generate_stage_summary(event_name, prev_stage, curr_stage, history)
    # layer2["world_state"]["events"][event_id]["stage_summaries"].append(summary)
```

- 요약 최대 500자, JSON `{"summary": "..."}` 형식으로 반환
- VertexAI `generate_summary()` 메서드 신규 추가 (`app/services/vertex_ai_service.py`)

### 디버그 상태 응답

모든 게임 API 응답에 `debug` 키 추가:

```json
{
  "scene_id": "...",
  "situation": "...",
  "debug": {
    "world_state": { ... },
    "char_states": { ... }
  }
}
```

프론트엔드 디버그 시트에서 렌더링.

### RAG 서비스 재작성 (`app/services/rag_service.py`)

**asyncpg + pgvector 완전 제거 → Supabase 전환**

`_build_chunks()` 청크 타입:

| 타입 | 크기 | 설명 |
|---|---|---|
| `world` | 1000자 슬라이딩(700자 스텝) | 세계 설정 텍스트 |
| `event` | 사건당 1개 | `[사건명] 발생조건: ... 설명: ... 필수등장인물: ...` |
| `character` | 캐릭터당 1개 | 이름/성격/목표/가치관/배경 |

`retrieve_relevant()` 우선순위:

1. **Supabase RPC** (`match_rag_chunks` SQL function) — 벡터 유사도 검색
2. **Python cosine fallback** — 전체 청크 가져와서 직접 코사인 계산
3. **Firestore fallback** — Supabase 미설정 시 Firestore 청크 컬렉션

Supabase RPC 설정 필요 시 SQL Editor에서 실행:

```sql
CREATE OR REPLACE FUNCTION match_rag_chunks(
  query_embedding vector(768),
  match_threshold float,
  match_count int,
  filter_content_id text
)
RETURNS TABLE (id text, type text, text text, similarity float)
LANGUAGE plpgsql
AS $$
BEGIN
  RETURN QUERY
  SELECT rc.id, rc.type, rc.text,
         1 - (rc.embedding <=> query_embedding) AS similarity
  FROM rag_chunks rc
  WHERE rc.content_id = filter_content_id
    AND 1 - (rc.embedding <=> query_embedding) > match_threshold
  ORDER BY rc.embedding <=> query_embedding
  LIMIT match_count;
END;
$$;
```

### 신규 환경변수 (v1.6)

```
# 이전 DATABASE_URL 제거
SUPABASE_URL=https://xxxx.supabase.co
SUPABASE_KEY=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...

# Upstash Redis (캐싱용, 선택)
UPSTASH_REDIS_URL=https://xxxx.upstash.io
UPSTASH_REDIS_TOKEN=...
```

### ContextBuilder 변경 (`app/services/context_builder.py`)

시스템 프롬프트: 이벤트 단계 0-6 + 이름, `stage_delta` 형식, 구조화 시간 반환 형식 포함.

이벤트 섹션에서 `priority`, `required_characters` 표시.

사용자 메시지: 구조화 시간 + 현재 단계/단계명/요약 미리보기 + 가능 이벤트 목록.

### ContentStructureExtractService 변경 (`app/services/content_structure_extract_service.py`)

- 프롬프트: `progress_max`/`is_key_event` → `priority`/`required_characters`
- `_normalize()`: `is_key_event=True → priority=2` 하위 호환성 처리
- `_mock_extract()`: 신규 이벤트 포맷 반환

---

## 테스트

`tests/test_v16_flows.py` — 37개 테스트 (외부 의존성 전부 Mock):

| 클래스 | 항목 수 | 내용 |
|---|---|---|
| `TestLoginFlow` | 4 | 티어별 한도, 세이브 슬롯 제한 |
| `TestContentCreation` | 7 | Event v1.6 모델, RAG 청크, extract 서비스 정규화, is_key_event 하위 호환 |
| `TestGameplayV16` | 12 | StoryManager 단계 전환/완료/상한, 가능 이벤트, 구조화 시간, 감정/관계 델타, 클램프, match_rate |
| `TestContextBuilderV16` | 5 | 프롬프트 단계명·format·priority 포함 여부 |
| `TestRagChunkQuality` | 6 | 코사인 수식, 청크 빌드 엣지케이스 |
| 독립 테스트 | 1 | 단계 요약 world_state 저장 통합 테스트 |

실행: `pytest tests/test_v16_flows.py -v`

---

## 주의사항 / 후속 작업

1. **Supabase `match_rag_chunks` SQL function** — 위 SQL을 Supabase SQL Editor에서 실행해야 RPC 벡터 검색 활성화. 미실행 시 Python cosine fallback으로 동작 (성능 저하).
2. **GCS Lifecycle 적용** — `storage.lifecycle.json`을 `gsutil lifecycle set storage.lifecycle.json gs://<BUCKET>` 명령으로 적용해야 24시간 자동 삭제 동작.
3. **이전 세션 하위 호환** — 기존 게임 세션의 `event_progress/event_flags` 데이터는 `context_builder.py`와 `game_service.py`의 fallback 로직이 처리. 신규 세션부터 v1.6 포맷으로 저장됨.
4. **v1.6 이전 콘텐츠의 Event 모델** — `progress_max` 필드가 Firestore에 남아 있어도 읽기 시 무시됨. 신규 저장/수정 시에는 v1.6 포맷만 기록됨.

# 프론트엔드 작업지시서 — Context 구조 추출 v2.5

> 백엔드 브랜치: `claude/backend-scene-event-v2.5-gBWaP`  
> 작성일: 2026-05-26 | 최종 수정: 2026-05-27

---

## 1. 개요

Context 구조 추출이 두 가지 방식으로 분리된다.

| 구분 | 대상 | 엔드포인트 | 방식 |
|------|------|------------|------|
| **무료 추출** | 모든 등급 | `POST /api/v1/content/extract-structure` | 단건 요청 → JSON 응답 |
| **유료 추출** | 모든 등급 (보석 1개 소모) | `POST /api/v1/content/extract-structure-stream` | SSE 스트리밍 → 진행상황 + JSON 응답 |

---

## 2. 추출 방식 선택

유료 추출은 **모든 등급의 사용자**가 사용할 수 있으며, 요청 시 **보석 1개**가 차감된다.  
무료 추출은 보석 소모 없이 사용 가능하다.

두 방식 중 선택은 사용자가 직접 결정하도록 UI를 구성한다.

```
UI 예시:
  [무료 추출]  빠른 분석, 보석 불필요
  [정밀 추출] ◆ 1보석  씬 단위 정밀 분석, 긴 소설에 권장
```

---

## 3. 공통 요청 파라미터

두 엔드포인트 모두 **동일한 Request Body** 사용:

```ts
interface ContentStructureExtractRequest {
  title?: string;          // max 45자
  synopsis?: string;       // max 200자
  context: string;         // 필수, min 100자
  max_characters: number;  // 1-10, 기본값 3 (pro_creator: 최대 10)
  max_events: number;      // 1-100, 기본값 9 (pro_creator: 최대 100)
}
```

---

## 4. 무료 추출 (기존 방식)

### 4-1. API 호출

```
POST /api/v1/content/extract-structure
Content-Type: application/json
Authorization: Bearer {token}
```

단건 요청, 동기 응답. 처리 시간은 context 길이에 따라 5~30초.

### 4-2. 응답 형식

```ts
interface ExtractResponse {
  characters: CharacterCreateRequest[];
  character_relationships: CharacterRelationship[];
  events: Event[];
  warnings: string[];
  audio_recommendations: AudioRecommendation;
}
```

응답 데이터는 **기존 콘텐츠 생성 폼에 직접 바인딩** 가능하다.

### 4-3. UI 처리

- 로딩 스피너 표시 (단순)
- 응답 완료 시 폼에 자동 채움
- `warnings` 배열이 비어 있지 않으면 토스트 또는 경고 배너 표시

---

## 5. 유료 추출 (v2.5 신규 방식)

### 5-1. SSE 연결

```
POST /api/v1/content/extract-structure-stream
Content-Type: application/json
Authorization: Bearer {token}
```

> `EventSource`는 GET 전용이므로 `fetch` + `ReadableStream`으로 SSE를 수신한다.

```ts
const response = await fetch('/api/v1/content/extract-structure-stream', {
  method: 'POST',
  headers: {
    'Content-Type': 'application/json',
    'Authorization': `Bearer ${token}`,
  },
  body: JSON.stringify(requestBody),
});

const reader = response.body!.getReader();
const decoder = new TextDecoder();

while (true) {
  const { done, value } = await reader.read();
  if (done) break;

  const lines = decoder.decode(value).split('\n');
  for (const line of lines) {
    if (!line.startsWith('data: ')) continue;
    const event = JSON.parse(line.slice(6));
    handleSseEvent(event);
  }
}
```

### 5-2. SSE 이벤트 형식

서버가 순서대로 전송하는 이벤트 목록:

#### ① 씬 추출 진행 (여러 번 수신)
```json
{
  "type": "progress",
  "stage": "scene_extraction",
  "accumulated_chars": 12400,
  "total_chars": 80000
}
```

#### ② 사건 구분 진행 (씬 개수만큼 수신)
```json
{
  "type": "progress",
  "stage": "event_determination",
  "processed_scenes": 23,
  "total_scenes": 87
}
```

#### ③ 전체 사건 관계 분석 (1회)
```json
{
  "type": "progress",
  "stage": "event_relationship"
}
```

#### ④ 최종 결과
```json
{
  "type": "result",
  "scenes": [...],
  "events": [...],
  "characters": [...],
  "scene_count": 87,
  "event_count": 12,
  "warnings": []
}
```

#### ⑤ 오류
```json
{
  "type": "error",
  "detail": "AI 호출 실패 메시지"
}
```

---

## 6. 진행상황 UI 설계 (유료 추출 전용)

사용자에게는 **3단계를 순서대로** 표시한다. 내부 처리 상세는 노출하지 않는다.

### 단계별 표시 문구

| 단계 | `stage` 값 | 표시 문구 | 진행률 표시 |
|------|-----------|-----------|-------------|
| 1단계 | `scene_extraction` | 장면을 분석하는 중… | `accumulated_chars / total_chars × 100%` |
| 2단계 | `event_determination` | 이야기 흐름을 파악하는 중… | `processed_scenes / total_scenes × 100%` |
| 3단계 | `event_relationship` | 사건 관계를 정리하는 중… | 불확정 (스피너) |

### 예시 UI 구조

```
┌─────────────────────────────────────────┐
│  Context 분석 중                         │
│                                         │
│  ● 장면을 분석하는 중…                    │
│  ████████████░░░░  62%  (49,600 / 80,000자)│
│                                         │
│  ○ 이야기 흐름을 파악하는 중…             │
│  ○ 사건 관계를 정리하는 중…              │
└─────────────────────────────────────────┘
```

- 현재 진행 중인 단계: 강조 + 진행 바
- 완료된 단계: 체크 아이콘
- 대기 중인 단계: 회색

---

## 7. 유료 추출 응답 데이터 형식

### 7-1. `events` 배열 — `SceneExtractedEvent`

```ts
interface SceneExtractedEvent {
  event_id: string;              // "evt_001", "evt_002", ...
  name: string;                  // 사건명 (20자 이내)
  summary: string;               // 100자 이내 요약 (최대 150)
  priority: 0 | 1 | 2 | 3;      // 0=긴급 1=메인 2=서브 3=일상
  scene_ids: string[];           // 이 사건에 속한 씬 ID 목록
  scene_stages: Record<string, string[]>; // {scene_id: [단계명, ...]}
  stage_range: [string, string]; // [최초단계, 최종단계]

  // ── 1차 발생조건 ────────────────────────────────────────
  first_occurrence_condition: {
    time: string;                             // 발생 시간 (예: "밤", "봄"), 없으면 ""
    character_changes: Record<string, string>; // {이름: 변경정보}
  };

  // ── 2차 발생조건 (다른 사건과의 관계) ───────────────────
  second_occurrence_condition: {
    event_stages: Array<{
      event_id: string;
      event_name: string;
      stage: number[];  // 해당 사건의 현재 단계가 이 목록 내에 있어야 조건 충족
    }>;
    event_results: Array<{
      event_id: string;
      event_name: string;
      stage: number;
      result: string;
    }>;
  };

  // ── 발생 트리거 — 캐릭터 조건 ──────────────────────────
  required_characters: string[];   // 반드시 등장해야 하는 캐릭터 이름 목록
  forbidden_characters: string[];  // 존재하면 사건 발생 불가인 캐릭터 이름 목록
  character_locations: Array<{     // 발생 조건: 캐릭터 위치
    character_name: string;
    location_keyword: string;
  }>;
  character_states: Array<{        // 발생 조건: 캐릭터 stat 범위
    character_name: string;
    stat: 'joy'|'anger'|'sadness'|'pleasure'|'stress'|'madness'|'lethargy'|'stamina'|'fatigue'|'injury';
    min_value: number | null;
    max_value: number | null;
  }>;
  character_relations: Array<{     // 발생 조건: 캐릭터 관계 수치 범위
    char_a: string;
    char_b: string;
    relation: 'affection'|'hostility'|'trust'|'fear';
    min_value: number | null;
    max_value: number | null;
  }>;

  // ── 캐릭터 행동맥락 (사건 내 등장 인물별) ─────────────
  character_actions: Record<string, {
    background?: string;    // 배경
    values?: string;        // 가치관
    restrictions?: string;  // 제약
    desires?: string;       // 욕망
    abilities?: string;     // 능력
    trauma?: string;        // 트라우마
  }>;
}
```

### 7-2. `characters` 배열 — `SceneExtractedCharacter`

추출 완료 후 **백엔드가 Firestore에 자동 저장**한다. 프론트엔드는 검토·편집 UI에 이 데이터를 활용한다.

```ts
interface SceneExtractedCharacter {
  name: string;
  titles: string[];  // 씬에서 사용된 호칭 목록 (중복 방지 참조용, 예: ["그", "선생님"])

  // 고정정보 (씬 원문 기반 추출 + 전체 사건 요약에서 보강)
  static: {
    gender?: 'male' | 'female' | 'unknown';
    age?: number | null;
    age_group?: '아동'|'청소년'|'청년'|'성인'|'중년'|'고령' | null;
    personality?: string;
    job?: string;
    appearance?: string;   // 전체 외모 설명
    face?: string;
    body_type?: string;
    skin_tone?: string;
    atmosphere?: string;
    speech_style?: string;
    talent?: string;
    // ── 2차 분석에서 추가 ────────
    secret?: string;    // 게임 중 드러날 수 있는 비밀
    hidden?: string;    // AI만 인지하는 내부 정보
    forbidden?: string; // 절대 금지 행동
  };

  // 행동정보 (전체 사건 요약 기반 추출)
  behavioral: {
    background?: string;    // 배경
    values?: string;        // 가치관
    restrictions?: string;  // 제약
    desires?: string;       // 욕망
    abilities?: string;     // 능력
    trauma?: string;        // 트라우마
    // goals / plans / tasks 는 포함되지 않음 (게임 중 동적 관리)
  };
}
```

### 7-3. `scenes` 배열 — `SceneInfo` (참고용)

```ts
interface SceneInfo {
  scene_id: string;
  text: string;                // 씬 원문 텍스트
  summary: string;             // 씬 요약
  characters: string[];        // 등장 인물명 목록
  event_id: string;            // 소속 사건 ID
  event_stage: number;         // 사건 내 서사 위치 (0.0~6.0 선형 보간)
  event_stage_labels: string[]; // 이 씬의 서사 단계 레이블
  // offset, size: 백엔드 내부용, 프론트엔드 무시 가능
}
```

---

## 8. 유료 결과 → 자동 저장 및 폼 매핑

유료 추출 완료 시 **백엔드가 Firestore에 사건·캐릭터를 자동 저장**한다.  
프론트엔드는 `result` 이벤트 수신 후 저장 완료 안내를 표시하고, 편집 화면으로 이동한다.

### 8-1. 자동 저장 항목

| 항목 | Firestore 저장 위치 | 처리 주체 |
|------|-------------------|----------|
| 사건 목록 (`events`) | `contents_private.events[]` | 백엔드 자동 |
| 캐릭터 목록 (`characters`) | `contents_private.characters[]` | 백엔드 자동 |
| 씬 청크 (`scenes`) | Supabase pgvector (RAG용) | 백엔드 자동 |

### 8-2. 사건(Event) 저장 구조

`SceneExtractedEvent`의 모든 트리거 조건이 `triggers` 필드로 저장된다.

| Firestore 필드 | 원본 필드 |
|---------------|----------|
| `event_id` | `event_id` |
| `name` | `name` |
| `description` | `summary` |
| `priority` | `priority` |
| `triggers.current_time` | `first_occurrence_condition.time` |
| `triggers.event_stages` | `second_occurrence_condition.event_stages` |
| `triggers.event_results` | `second_occurrence_condition.event_results` |
| `triggers.required_characters` | `required_characters` |
| `triggers.forbidden_characters` | `forbidden_characters` |
| `triggers.character_locations` | `character_locations` |
| `triggers.character_states` | `character_states` |
| `triggers.character_relations` | `character_relations` |

### 8-3. 캐릭터(Character) 저장 구조

`SceneExtractedCharacter`의 `static`/`behavioral`이 각 필드에 분배된다.

| Firestore 필드 | 원본 필드 | 비고 |
|---------------|----------|------|
| `static.name` | `name` | |
| `static.gender` | `static.gender` | 없으면 `"unknown"` |
| `static.age` | `static.age` | |
| `static.personality` | `static.personality` | |
| `static.job` | `static.job` | |
| `static.appearance` | `static.appearance` | |
| `static.face` | `static.face` | |
| `static.body_type` | `static.body_type` | |
| `static.skin_tone` | `static.skin_tone` | |
| `static.atmosphere` | `static.atmosphere` | |
| `static.speech_style` | `static.speech_style` | |
| `static.talent` | `static.talent` | |
| `static.secret` | `static.secret` | 2차 분석 추출 |
| `static.hidden` | `static.hidden` | 2차 분석 추출 |
| `static.forbidden` | `static.forbidden` | 2차 분석 추출 |
| `behavioral.background` | `behavioral.background` | |
| `behavioral.values` | `behavioral.values` | |
| `behavioral.restrictions` | `behavioral.restrictions` | |
| `behavioral.desires` | `behavioral.desires` | |
| `behavioral.abilities` | `behavioral.abilities` | |
| `behavioral.trauma` | `behavioral.trauma` | |
| `behavioral.goals` | 없음 | 기본값 `""` |
| `behavioral.plans` | 없음 | 기본값 `""` |
| `behavioral.tasks` | 없음 | 기본값 `""` |

### 8-4. 추출 후 UX 흐름

```
SSE result 수신
  → "분석 완료! 사건 {N}개, 캐릭터 {M}명이 저장되었습니다." 토스트
  → [콘텐츠 편집으로 이동] 버튼 표시
  → 편집 화면: 사건·캐릭터 카드 검토 + 누락 필드 입력 안내
```

---

## 9. 에러 처리

| 상황 | 처리 방법 |
|------|----------|
| HTTP 429 | "오늘 추출 횟수를 초과했습니다." 토스트 |
| HTTP 403 | "권한이 없습니다." (등급 확인 유도) |
| HTTP 400 보석 부족 | "보석이 부족합니다. (1보석 필요)" → 보석 충전 화면 유도 |
| SSE `type: "error"` | `detail` 메시지를 에러 다이얼로그로 표시 |
| SSE 연결 끊김 | "분석 중 연결이 끊겼습니다. 다시 시도해주세요." + 재시도 버튼 |
| 응답 없음 (타임아웃) | 5분 후 클라이언트 측 타임아웃 처리 |

---

## 10. 보석 소모 안내 (유료 추출)

`/extract-structure-stream` 요청 시 백엔드에서 **보석 1개를 SSE 시작 전에 자동 차감**한다.  
잔액 부족 시 HTTP 400 반환 (`"보석이 부족합니다. (1보석 필요)"`).  
프론트엔드는 요청 전 잔액을 확인하거나, 400 응답 시 보석 충전 화면으로 유도한다.

---

## 11. 구현 우선순위

1. **필수 (v2.5 출시 블로커)**
   - [ ] 무료 추출: 기존 UI 유지 (변경 없음)
   - [ ] 유료 추출: SSE 연결 + 이벤트 파싱
   - [ ] 진행상황 3단계 UI
   - [ ] 추출 완료 후 "저장 완료" 안내 + 편집 이동 버튼

2. **필수 (데이터 편집)**
   - [ ] 사건 카드: 트리거 조건 필드 편집 UI (required_characters, character_states 등)
   - [ ] 캐릭터 카드: static(고정정보) + behavioral(행동정보) 분리 편집 UI
   - [ ] `secret`/`hidden`/`forbidden` 필드 편집 UI (민감정보 마스킹 고려)
   - [ ] `warnings` 표시

3. **필수 (게임 플레이 상태 표시)**
   - [ ] 캐릭터 정신 상태 (`mental`: 평온/이성/의지) UI 표시
   - [ ] 캐릭터 신체 상태 (`physical`: 체력/피로/부상) UI 표시
   - [ ] 캐릭터 위치 (`location`: region/place) 장면 헤더 표시
   - [ ] 캐릭터 외관 (`appearance`: outfit/hair) 스프라이트 연동

4. **선택 (UX 향상)**
   - [ ] 씬 뷰어: `scenes` 배열로 씬별 요약 + 소속 사건 시각화
   - [ ] 사건 타임라인: `scene_stages` + `event_stage` 기반 서사 단계 표시
   - [ ] 캐릭터 호칭 목록(`titles`) 표시

---

## 12. 게임 플레이 — 캐릭터 상태 변경정보 (v2.5)

게임 진행 중 AI가 반환하는 `state_changes.char_states` 구조:

### 12-1. 캐릭터 상태 변경 필드

```ts
interface CharStateChanges {
  // 감정 수치 변화량
  emotion_delta?: { 희?: number; 노?: number; 애?: number; 락?: number };

  // 정신 수치 변화량 (0:나쁨 ~ 100:좋음)
  mental_delta?: {
    평온?: number;  // 스트레스-평온
    이성?: number;  // 광기-이성
    의지?: number;  // 무기력-의지
  };

  // 신체 수치 변화량 (0:나쁨 ~ 100:좋음)
  physical_delta?: {
    체력?: number;
    피로?: number;
    부상?: number;
  };

  // 위치 변경 (키워드 텍스트)
  location?: {
    region?: string;  // 지역명 (예: "왕도", "북부 산악")
    place?: string;   // 장소명 (예: "왕궁 정원", "선술집")
  };

  // 외관 변경
  appearance?: {
    outfit?: string;
    hair?: string;
  };

  // 관계 수치 변화량
  relationship_delta?: Record<string, {
    호의?: number; 악의?: number; 신뢰?: number; 두려움?: number;
  }>;

  purpose?: string | null;
  values?: string | null;
  reveal_secret?: string | null;  // 공개된 secret 내용
}
```

### 12-2. 세션 초기값

`init_char_states` 시 모든 캐릭터의 초기값:

| 필드 | 초기값 |
|------|--------|
| `mental.평온` | 50 |
| `mental.이성` | 100 |
| `mental.의지` | 100 |
| `physical.체력` | 100 |
| `physical.피로` | 100 |
| `physical.부상` | 100 |
| `location.region` | `""` |
| `location.place` | `""` |
| `appearance.outfit` | `""` |
| `appearance.hair` | `""` |

### 12-3. UI 표시 가이드

- **정신/신체 수치**: 상태바 또는 아이콘으로 표시. 100에 가까울수록 정상, 0에 가까울수록 위험.
- **위치**: 장면 헤더 또는 캐릭터 카드에 "지역 > 장소" 형태로 표시.
- **외관**: 캐릭터 스프라이트 오버레이 또는 장면 묘사에 자동 반영.
- `delta` 필드는 변화량이므로 세션 상태(`layer2_state.char_states`)에 누적 적용은 **백엔드가 처리**한다. 프론트엔드는 최신 `layer2_state` 스냅샷을 표시하면 된다.

---

## 13. 가능한 사건 목록 (게임 플레이)

백엔드가 자동 관리하는 `world_state.possible_event_ids` 관련 동작:

- **세션 시작**: `active_event_ids = [evt_001(도입부)]`, `possible_event_ids = []`
- **사건 단계 변경 시**: 서버가 `possible_event_ids`를 자동 재계산하여 응답
- 프론트엔드는 `world_state.possible_event_ids`를 별도로 관리할 필요 없음

### 트리거 조건 — 체크 주체 구분

**서버 사이드 체크** (Firestore 저장값 기준):

| 필드 | 설명 |
|------|------|
| `triggers.event_stages` | `stage: number[]` — 다른 사건의 현재 단계가 목록 내에 있어야 함 |
| `triggers.character_states` | stat 범위 — 이름: `joy/anger/sadness/pleasure/stress/madness/lethargy/stamina/fatigue/injury` |
| `triggers.character_relations` | 관계 수치 범위 — 이름: `affection/hostility/trust/fear` |
| `triggers.required_characters` | 잠금 해제된 캐릭터 필수 조건 |
| `triggers.forbidden_characters` | 잠금 해제 시 사건 불가 조건 |

**AI 사이드 체크** (RAG 가중치에 영향):

| 필드 | 설명 |
|------|------|
| `triggers.event_results` | 다른 사건의 결과 텍스트 일치율 |
| `triggers.character_locations` | 캐릭터 위치 키워드 일치율 |
| `triggers.current_time` | 현재 시간 상태 일치율 |

---

## 14. 타입 정의 파일 (TypeScript)

> 아래 인터페이스를 `types/extract.ts`에 정의하여 사용.

```ts
// types/extract.ts

export interface ContentStructureExtractRequest {
  title?: string;
  synopsis?: string;
  context: string;
  max_characters?: number;
  max_events?: number;
}

// ── 무료 추출 응답 ──────────────────────────────────────

export interface FreeExtractResponse {
  characters: CharacterCreateRequest[];
  character_relationships: CharacterRelationship[];
  events: Event[];
  warnings: string[];
  audio_recommendations: AudioRecommendation;
}

// ── 유료 추출 SSE 이벤트 ────────────────────────────────

export type SseEvent =
  | { type: 'progress'; stage: 'scene_extraction'; accumulated_chars: number; total_chars: number }
  | { type: 'progress'; stage: 'event_determination'; processed_scenes: number; total_scenes: number }
  | { type: 'progress'; stage: 'event_relationship' }
  | { type: 'result'; scenes: SceneInfo[]; events: SceneExtractedEvent[]; characters: SceneExtractedCharacter[]; scene_count: number; event_count: number; warnings: string[] }
  | { type: 'error'; detail: string };

// ── 씬 ─────────────────────────────────────────────────

export interface SceneInfo {
  scene_id: string;
  text: string;
  summary: string;
  characters: string[];
  event_id: string;
  event_stage: number;         // 0.0~6.0, 사건 내 서사 위치
  event_stage_labels: string[];
}

// ── 사건 ────────────────────────────────────────────────

export interface SceneExtractedEvent {
  event_id: string;
  name: string;
  summary: string;
  priority: 0 | 1 | 2 | 3;
  scene_ids: string[];
  scene_stages: Record<string, string[]>;
  stage_range: [string, string];
  first_occurrence_condition: {
    time: string;
    character_changes: Record<string, string>;
  };
  second_occurrence_condition: {
    event_stages: Array<{ event_id: string; event_name: string; stage: number[] }>;
    event_results: Array<{ event_id: string; event_name: string; stage: number; result: string }>;
  };
  required_characters: string[];
  forbidden_characters: string[];
  character_locations: Array<{ character_name: string; location_keyword: string }>;
  character_states: Array<{
    character_name: string;
    stat: string;
    min_value: number | null;
    max_value: number | null;
  }>;
  character_relations: Array<{
    char_a: string;
    char_b: string;
    relation: string;
    min_value: number | null;
    max_value: number | null;
  }>;
  character_actions: Record<string, {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  }>;
}

// ── 캐릭터 ──────────────────────────────────────────────

export interface SceneExtractedCharacter {
  name: string;
  titles: string[];
  static: {
    gender?: 'male' | 'female' | 'unknown';
    age?: number | null;
    age_group?: string | null;
    personality?: string;
    job?: string;
    appearance?: string;
    face?: string;
    body_type?: string;
    skin_tone?: string;
    atmosphere?: string;
    speech_style?: string;
    talent?: string;
    secret?: string;
    hidden?: string;
    forbidden?: string;
  };
  behavioral: {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  };
}

// ── 게임 플레이 캐릭터 상태 (v2.5) ─────────────────────

export interface CharMentalState {
  평온: number;  // 0:스트레스 ~ 100:평온
  이성: number;  // 0:광기 ~ 100:이성
  의지: number;  // 0:무기력 ~ 100:의지
}

export interface CharPhysicalState {
  체력: number;
  피로: number;
  부상: number;
}

export interface CharLocation {
  region: string;
  place: string;
}

export interface CharAppearance {
  outfit: string;
  hair: string;
}

export interface CharStateChanges {
  emotion_delta?: { 희?: number; 노?: number; 애?: number; 락?: number };
  mental_delta?: Partial<CharMentalState>;
  physical_delta?: Partial<CharPhysicalState>;
  location?: Partial<CharLocation>;
  appearance?: Partial<CharAppearance>;
  relationship_delta?: Record<string, { 호의?: number; 악의?: number; 신뢰?: number; 두려움?: number }>;
  purpose?: string | null;
  values?: string | null;
  reveal_secret?: string | null;
}
```

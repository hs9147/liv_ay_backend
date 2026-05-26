# 프론트엔드 작업지시서 — Context 구조 추출 v2.5

> 백엔드 브랜치: `claude/backend-scene-event-v2.5-gBWaP`  
> 작성일: 2026-05-26

---

## 1. 개요

Context 구조 추출이 두 가지 방식으로 분리된다.

| 구분 | 대상 | 엔드포인트 | 방식 |
|------|------|------------|------|
| **무료 추출** | free / creator 등급 | `POST /api/v1/content/extract-structure` | 단건 요청 → JSON 응답 |
| **유료 추출** | pro_creator 등급 | `POST /api/v1/content/extract-structure-stream` | SSE 스트리밍 → 진행상황 + JSON 응답 |

---

## 2. 등급 판별 조건

```
유료 추출 활성화 조건:
  user.creator_grade === 'pro_creator'

그 외 모든 등급(free, creator 포함) → 무료 추출 사용
```

유저 정보는 기존 `/api/v1/auth/me` 또는 세션에 캐시된 `creator_grade` 값으로 판별한다.

---

## 3. 공통 요청 파라미터

두 엔드포인트 모두 **동일한 Request Body** 사용:

```ts
interface ContentStructureExtractRequest {
  title?: string;       // max 45자
  synopsis?: string;    // max 200자
  context: string;      // 필수, min 100자
  max_characters: number; // 1-10, 기본값 3 (pro_creator: 최대 10)
  max_events: number;   // 1-100, 기본값 9 (pro_creator: 최대 100)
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

### `events` 배열 — `SceneExtractedEvent`

```ts
interface SceneExtractedEvent {
  event_id: string;              // "evt_001", "evt_002", ...
  name: string;                  // 사건명 (20자 이내)
  summary: string;               // 100자 이내 요약 (최대 150)
  priority: 0 | 1 | 2 | 3;      // 0=긴급 1=메인 2=서브 3=일상
  scene_ids: string[];           // 이 사건에 속한 씬 ID 목록
  scene_stages: Record<string, string[]>; // {scene_id: [단계명, ...]}
  stage_range: [string, string]; // [최초단계, 최종단계]
  first_occurrence_condition: {
    time: string;                // 발생 시간 (예: "밤", "봄")
    character_changes: Record<string, string>; // {이름: 변경정보}
  };
  second_occurrence_condition: {
    event_stages: Array<{ event_id: string; event_name: string; stage: number }>;
    event_results: Array<{ event_id: string; event_name: string; stage: number; result: string }>;
  };
  character_actions: Record<string, {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  }>;
}
```

### `characters` 배열 — `SceneExtractedCharacter`

```ts
interface SceneExtractedCharacter {
  name: string;
  titles: string[];      // 씬에서 사용된 호칭 목록 (중복 방지 참조용)
  static_info: string;   // 씬별 누적 고정정보 텍스트 (외모·성격 원문)
  actions: {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  };
}
```

### `scenes` 배열 — `SceneInfo` (참고용)

```ts
interface SceneInfo {
  scene_id: string;
  text: string;               // 씬 원문 텍스트
  summary: string;            // 씬 요약
  characters: string[];       // 등장 인물명 목록
  event_id: string;           // 소속 사건 ID
  event_stage_labels: string[]; // 이 씬의 서사 단계 레이블
}
```

---

## 8. 유료 결과 → 콘텐츠 생성 폼 매핑

유료 추출 결과(`SceneExtractedEvent`, `SceneExtractedCharacter`)는 기존 콘텐츠 생성 폼 필드와 구조가 다르다. 아래 매핑을 적용한다.

### 8-1. 사건(Event) 매핑

| 콘텐츠 폼 필드 | 유료 추출 원본 필드 | 비고 |
|--------------|------------------|------|
| `event_id` | `event_id` | 그대로 사용 |
| `name` | `name` | 그대로 사용 |
| `description` | `summary` | 요약을 설명으로 사용 |
| `priority` | `priority` | 그대로 사용 |
| `triggers.current_time` | `first_occurrence_condition.time` | 빈 문자열이면 생략 |
| `triggers.event_stages` | `second_occurrence_condition.event_stages` | 배열 그대로 |
| `triggers.event_results` | `second_occurrence_condition.event_results` | 배열 그대로 |
| `required_characters` | `character_actions`의 키 목록 | 등장 캐릭터 이름 |
| `allow_repeat` | 없음 | 기본값 `false` |

### 8-2. 캐릭터(Character) 매핑

유료 추출은 `static_info` (원문 텍스트)와 `actions` (행동정보)를 제공한다. 기존 폼은 구조화된 필드가 필요하므로 **사용자가 직접 확인·수정**하도록 UI를 구성한다.

| 콘텐츠 폼 필드 | 유료 추출 원본 필드 | 처리 방법 |
|--------------|------------------|----------|
| `static.name` | `name` | 그대로 사용 |
| `static.appearance` | `static_info` 첫 500자 | 수동 확인 필요 |
| `behavioral.background` | `actions.background` | 그대로 사용 |
| `behavioral.values` | `actions.values` | 그대로 사용 |
| `behavioral.restrictions` | `actions.restrictions` | 그대로 사용 |
| `behavioral.desires` | `actions.desires` | 그대로 사용 |
| `behavioral.abilities` | `actions.abilities` | 그대로 사용 |
| `behavioral.trauma` | `actions.trauma` | 그대로 사용 |
| 나머지 `static.*` 필드 | 없음 | 사용자 입력 필요 |

> **권장 UX**: 유료 추출 완료 후 "캐릭터 정보 자동 채움" 단계를 별도로 표시하고, 원문(`static_info`) 패널과 채워진 폼 필드를 나란히 보여주어 사용자가 검토·수정할 수 있게 한다.

---

## 9. 에러 처리

| 상황 | 처리 방법 |
|------|----------|
| HTTP 429 | "오늘 추출 횟수를 초과했습니다." 토스트 |
| HTTP 403 | "권한이 없습니다." (등급 확인 유도) |
| SSE `type: "error"` | `detail` 메시지를 에러 다이얼로그로 표시 |
| SSE 연결 끊김 (네트워크 오류) | "분석 중 연결이 끊겼습니다. 다시 시도해주세요." + 재시도 버튼 |
| 응답 없음 (타임아웃) | 5분 후 클라이언트 측 타임아웃 처리 |

---

## 10. 백엔드 선행 작업 요청 (백엔드 팀 확인 필요)

현재 `/extract-structure-stream`에 pro_creator 전용 게이트가 없다. 아래 중 하나를 백엔드에서 적용해야 한다:

- **옵션 A**: 엔드포인트 내에서 `creator_grade != 'pro_creator'`이면 HTTP 403 반환
- **옵션 B**: 보석(gem) 1개 소모 로직 추가 (등록 시 `register_with_gem`과 동일한 패턴)

프론트엔드는 백엔드 게이트가 확정되면 해당 오류 코드를 처리한다.

---

## 11. 구현 우선순위

1. **필수 (v2.5 출시 블로커)**
   - [ ] 등급 판별 로직 구현
   - [ ] 무료 추출: 기존 UI 유지 (변경 없음)
   - [ ] 유료 추출: SSE 연결 + 이벤트 파싱
   - [ ] 진행상황 3단계 UI

2. **필수 (데이터 처리)**
   - [ ] 유료 결과 → 콘텐츠 폼 자동 매핑
   - [ ] `static_info` 원문 패널 표시 (캐릭터 검토용)
   - [ ] `warnings` 표시

3. **선택 (UX 향상)**
   - [ ] 씬 뷰어: `scenes` 배열로 씬별 요약 + 소속 사건 시각화
   - [ ] 사건 타임라인: `scene_stages` 기반 서사 단계 표시
   - [ ] 캐릭터 호칭 목록(`titles`) 표시

---

## 12. 타입 정의 파일 (TypeScript)

> 위 인터페이스를 그대로 `types/extract.ts`에 정의하여 사용.

```ts
// types/extract.ts

export interface ContentStructureExtractRequest {
  title?: string;
  synopsis?: string;
  context: string;
  max_characters?: number;
  max_events?: number;
}

// ── 무료 추출 응답 ──────────────────────────────

export interface FreeExtractResponse {
  characters: CharacterCreateRequest[];
  character_relationships: CharacterRelationship[];
  events: Event[];
  warnings: string[];
  audio_recommendations: AudioRecommendation;
}

// ── 유료 추출 SSE 이벤트 ────────────────────────

export type SseProgressEvent =
  | { type: 'progress'; stage: 'scene_extraction'; accumulated_chars: number; total_chars: number }
  | { type: 'progress'; stage: 'event_determination'; processed_scenes: number; total_scenes: number }
  | { type: 'progress'; stage: 'event_relationship' }
  | { type: 'result'; scenes: SceneInfo[]; events: SceneExtractedEvent[]; characters: SceneExtractedCharacter[]; scene_count: number; event_count: number; warnings: string[] }
  | { type: 'error'; detail: string };

export interface SceneInfo {
  scene_id: string;
  text: string;
  summary: string;
  characters: string[];
  event_id: string;
  event_stage_labels: string[];
}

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
    event_stages: Array<{ event_id: string; event_name: string; stage: number }>;
    event_results: Array<{ event_id: string; event_name: string; stage: number; result: string }>;
  };
  character_actions: Record<string, {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  }>;
}

export interface SceneExtractedCharacter {
  name: string;
  titles: string[];
  static_info: string;
  actions: {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  };
}
```

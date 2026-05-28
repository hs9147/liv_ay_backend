# 프론트엔드 API 레퍼런스 — v2.6

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`  
> 작성일: 2026-05-28

---

## v2.5 → v2.6 변경 요약

| 항목 | v2.5 | v2.6 |
|------|------|------|
| 무료 추출(`/extract-structure`) 응답 형식 | `ContentStructureExtractResponse` (구 형식) | `SceneStructureExtractResponse` (신 형식, 유료와 동일) |
| `second_occurrence_condition.event_stages[].stage` | `stage: number[]` | `min_stage: number, max_stage: number` |
| `SceneInfo.canonical_characters` | 없음 | 추가 |
| `SceneExtractedEvent.world_state` | 없음 | 추가 |
| `SceneExtractedCharacter.static` 내 `secret/hidden/forbidden` | 신 버전만 | 구·신 버전 모두 동일 |

---

## 1. 추출 결과 구조

### 1-1. 공통 응답 형식 (`SceneStructureExtractResponse`)

무료 추출(`/extract-structure`)과 유료 추출(`/extract-structure-stream`의 `result` 이벤트) 모두 **동일한 형식**을 반환한다.

```ts
interface SceneStructureExtractResponse {
  scenes: SceneInfo[];
  events: SceneExtractedEvent[];
  characters: SceneExtractedCharacter[];
  scene_count: number;
  event_count: number;
  warnings: string[];
}
```

### 1-2. `SceneInfo`

```ts
interface SceneInfo {
  scene_id: string;            // "scene_001", "scene_002", ...
  text: string;                // 씬 원문 텍스트
  summary: string;             // 씬 요약
  characters: string[];        // 씬에서 등장한 호칭 목록 (정규화 전 원본)
  canonical_characters: string[]; // 정규화된 실명 목록 (characters 대신 사용 권장)
  event_id: string;            // 소속 사건 ID ("evt_001", ...)
  event_stage: number;         // 사건 내 서사 위치 (0.0~6.0 선형 보간)
  event_stage_labels: string[]; // ["도입", "전개"] 등 서사 단계 레이블

  // 백엔드 내부용 — 프론트엔드 무시 가능
  offset: number;              // 원본 context 내 시작 위치
  size: number;                // 원본 context 내 길이
}
```

### 1-3. `SceneExtractedEvent`

```ts
interface SceneExtractedEvent {
  event_id: string;            // "evt_001", "evt_002", ...
  name: string;                // 사건명 (20자 이내)
  summary: string;             // 100자 이내 요약 (최대 150)
  priority: 0 | 1 | 2 | 3;   // 0=긴급 1=메인 2=서브 3=일상

  scene_ids: string[];
  scene_stages: Record<string, string[]>; // {scene_id: ["도입", "전개"]}
  stage_range: [string, string];          // [최초단계, 최종단계]

  // ── 1차 발생조건 ────────────────────────────────────────────
  first_occurrence_condition: {
    time: string;                              // "밤", "봄" 등, 없으면 ""
    character_changes: Record<string, string>; // {이름: 변경정보}
  };

  // ── 2차 발생조건 ─────────────────────────────────────────────
  second_occurrence_condition: {
    event_stages: Array<{
      event_id: string;
      event_name: string;
      min_stage: number;   // ★ v2.6 변경: stage[] → min_stage/max_stage
      max_stage: number;
    }>;
    event_results: Array<{
      event_id: string;
      event_name: string;
      stage: number;
      result: string;
    }>;
  };

  // ── 발생 트리거 조건 ──────────────────────────────────────────
  required_characters: string[];
  forbidden_characters: string[];
  character_locations: Array<{
    character_name: string;
    location_keyword: string;
  }>;
  character_states: Array<{
    character_name: string;
    stat: 'joy'|'anger'|'sadness'|'pleasure'|'stress'|'madness'|'lethargy'|'stamina'|'fatigue'|'injury';
    min_value: number | null;
    max_value: number | null;
  }>;
  character_relations: Array<{
    char_a: string;
    char_b: string;
    relation: 'affection' | 'hostility' | 'trust' | 'fear'; // ★ 영어 키
    min_value: number | null;
    max_value: number | null;
  }>;

  // ── 캐릭터 행동맥락 ────────────────────────────────────────────
  character_actions: Record<string, {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
  }>;

  // ── 세계 상태 (발생 시점 스냅샷) ─────────────────────────────
  world_state: {           // ★ v2.6 추가
    era?: string;
    period?: string;
    date?: string;
    time_of_day?: string;
    region?: string;
    place?: string;
  };
}
```

### 1-4. `SceneExtractedCharacter`

```ts
interface SceneExtractedCharacter {
  name: string;
  titles: string[];     // 씬에서 사용된 호칭 목록 (예: ["그", "선생님"])

  static: {
    gender?: 'male' | 'female' | 'unknown';
    age?: number | null;
    age_group?: '아동'|'청소년'|'청년'|'성인'|'중년'|'고령' | null;
    personality?: string;
    job?: string;
    appearance?: string;
    face?: string;
    body_type?: string;
    skin_tone?: string;
    atmosphere?: string;
    speech_style?: string;
    talent?: string;
    secret?: string;     // 게임 중 드러날 수 있는 비밀
    hidden?: string;     // AI만 인지하는 내부 정보
    forbidden?: string;  // 절대 금지 행동
  };

  behavioral: {
    background?: string;
    values?: string;
    restrictions?: string;
    desires?: string;
    abilities?: string;
    trauma?: string;
    // goals / plans / tasks 없음 (게임 중 동적 관리)
  };
}
```

---

## 2. 게임 플레이 응답 구조

### 2-1. `POST /api/v1/game/start` 응답

```ts
interface StartGameResponse {
  session_id: string;
  slot: number;
  is_new: boolean;       // false이면 기존 세션 재개

  // 첫 번째 장면 (SceneResponse 구조, 아래 참조)
  first_scene: SceneResponse | null;

  // 캐릭터 상태 스냅샷 (세션 초기값 또는 재개 시 저장된 값)
  char_states: CharStatesMap;

  // 디버그 (운영 빌드에서 숨겨도 무방)
  debug: {
    world_state: WorldState;
  };
}
```

### 2-2. `POST /api/v1/game/next` 응답

```ts
interface NextSceneResponse extends SceneResponse {
  coin_spent: number;          // 이번 턴 소모 코인 (커스텀 입력 시 1코인)
  coin_balance: number;        // 현재 잔액
  should_show_rating: boolean; // true이면 별점 요청 UI 표시
  turn_count: number;          // 현재 턴 번호 (1부터 시작)

  char_states: CharStatesMap;  // 이번 턴 반영 후 최신 상태

  bgm_hint: BgmHint | null;
  sfx_hints: string[];
  tts_configs: TtsConfig[];

  debug: {
    world_state: WorldState;
  };
}
```

### 2-3. `SceneResponse` (장면 공통 구조)

```ts
interface SceneResponse {
  scene_id: string;        // 8자리 UUID (매 장면마다 고유)
  status: 'ready' | 'processing' | 'error';
  situation: string;       // 현재 상황 묘사 (등장인물 외관 포함)
  dialogue: string;        // "캐릭터이름: 대화와 행동 묘사" 형식

  characters_on_scene: Array<{
    character_id: string;
    index: number;
    current_state: {
      mood: string;              // 현재 감정 키워드
      outfit: string;
      position: string;          // "left", "center", "right"
      position_index: number;
    };
    image_url: string | null;
  }>;

  choices: Array<{
    id: number;
    text: string;
    is_custom: boolean;
    choice_type: 'conservative' | 'progressive' | 'move' | 'custom' | null;
    estimated_change: number | null;  // 예상 수치 변화량 (5~20)
    estimated_risk: number | null;    // 예상 리스크 % (5~30)
  }>;

  outcome_description: string | null; // 이전 유저 행동 결과 묘사, 첫 장면은 null
  ai_understood: string | null;       // AI가 이해한 유저 행동 요약

  background_image_url: string | null;
  coin_spent: number;   // 이 장면의 코인 소모 (SceneResponse 단독 사용 시)

  // state_changes: 내부 처리용, 응답에 포함될 수 있으나 프론트엔드 직접 사용 불필요
  // (char_states 스냅샷을 상위 응답에서 직접 제공)
}
```

### 2-4. `CharStatesMap` — 캐릭터 상태 맵

```ts
// key: 캐릭터 이름
type CharStatesMap = Record<string, CharState>;

interface CharState {
  // 동적 행동 (AI가 게임 중 갱신)
  goals: string;
  plans: string;
  tasks: string;

  location: {
    region: string;  // 지역명
    place: string;   // 장소명
  };

  appearance: {
    outfit: string;
    hair: string;
  };

  // 감정 수치 (0~100)
  emotion: {
    희: number;  // 기쁨
    노: number;  // 분노
    애: number;  // 슬픔
    락: number;  // 즐거움
  };

  // 정신 수치 (0=최악 ~ 100=최상)
  mental: {
    평온: number;  // 0=극도 스트레스 ~ 100=완전한 평온 (초기: 50)
    이성: number;  // 0=광기 ~ 100=완전한 이성 (초기: 100)
    의지: number;  // 0=무기력 ~ 100=강한 의지 (초기: 100)
  };

  // 신체 수치 (0=최악 ~ 100=최상)
  physical: {
    체력: number;  // 초기: 100
    피로: number;  // 초기: 100 (피로 없음 = 100)
    부상: number;  // 초기: 100 (부상 없음 = 100)
  };

  // 관계 수치 (0~100, 다른 캐릭터 이름이 key)
  relationships: Record<string, {
    호의: number;
    악의: number;
    신뢰: number;
    두려움: number;
  }>;

  revealed_secrets: string[];  // 게임 중 공개된 secret 목록
}
```

**초기값 표**

| 필드 | 초기값 |
|------|--------|
| `mental.평온` | 50 |
| `mental.이성` | 100 |
| `mental.의지` | 100 |
| `physical.체력` | 100 |
| `physical.피로` | 100 |
| `physical.부상` | 100 |
| `emotion.*` | 50 |
| `location.*` | `""` |
| `appearance.*` | `""` |

### 2-5. `WorldState` — 세계 상태

```ts
interface WorldState {
  current_time: {
    year: string;
    date: string;
    day_of_week: string;
    time_period: 'dawn' | 'morning' | 'afternoon' | 'evening' | 'midnight' | string;
  };
  current_site: {
    region: string;
    place: string;
  };
  events: Record<string, {
    stage: number;          // 0.0~6.0 (0=미발생, 1=도입, ..., 6=종료)
    stage_summaries: string[];
    similarity: number;     // 0.0~1.0 RAG 유사도 (내부용)
  }>;
  active_event_ids: string[];    // 현재 진행 중인 사건
  finished_event_ids: string[];  // 종료된 사건
  possible_event_ids: string[];  // 다음에 발생 가능한 사건 (서버 자동 계산)
}
```

### 2-6. 오디오 힌트

```ts
interface BgmHint {
  track_type: 'event' | 'character' | 'place' | 'situation' | 'theme';
  url: string;
  action: 'play' | 'stop';
}

// sfx_hints: string[] — 효과음 이벤트 키 목록 (예: ["fight", "door_open"])

interface TtsConfig {
  character_id: string;
  text: string;
  // 추가 음성 파라미터 (tone, pitch, speed 등)
}
```

### 2-7. `POST /api/v1/game/hint` 응답

```ts
interface HintResponse {
  hint: string;
  coin_spent: number;    // 항상 1
  coin_balance: number;
}
```

---

## 3. 트리거 조건 — 서버 vs AI 체크 구분

서버 사이드(확정 판단)와 AI 사이드(RAG 가중치)는 역할이 다르다.

**서버 사이드** (Firestore 저장값으로 판단):

| 필드 | 내용 |
|------|------|
| `second_occurrence_condition.event_stages` | 다른 사건의 stage가 `min_stage`~`max_stage` 범위 내 |
| `character_states` | stat 수치 범위 조건 |
| `character_relations` | 관계 수치 범위 조건 |
| `required_characters` | 필수 캐릭터 잠금 해제 여부 |
| `forbidden_characters` | 금지 캐릭터 잠금 해제 시 사건 비활성 |

**AI 사이드** (씬 청크 RAG 가중치에 영향):

| 필드 | 내용 |
|------|------|
| `second_occurrence_condition.event_results` | 다른 사건의 결과 텍스트 일치율 |
| `character_locations` | 캐릭터 위치 키워드 일치율 |
| `first_occurrence_condition.time` | 현재 시간 상태 일치율 |

---

## 4. 주요 타입 정의 (TypeScript)

> `types/game.ts` 또는 `types/extract.ts`에 정의 권장

```ts
// types/extract.ts

export interface ContentStructureExtractRequest {
  title?: string;         // max 45자
  synopsis?: string;      // max 200자
  context: string;        // min 100자
  max_characters?: number; // 기본 3
  max_events?: number;    // 기본 9
}

export interface SceneStructureExtractResponse {
  scenes: SceneInfo[];
  events: SceneExtractedEvent[];
  characters: SceneExtractedCharacter[];
  scene_count: number;
  event_count: number;
  warnings: string[];
}

export type SseProgressEvent =
  | { type: 'progress'; stage: 'scene_extraction'; accumulated_chars: number; total_chars: number }
  | { type: 'progress'; stage: 'event_determination'; processed_scenes: number; total_scenes: number }
  | { type: 'progress'; stage: 'event_relationship' };

export type SseEvent =
  | SseProgressEvent
  | ({ type: 'result' } & SceneStructureExtractResponse)
  | { type: 'error'; detail: string };

export interface SceneInfo {
  scene_id: string;
  text: string;
  summary: string;
  characters: string[];
  canonical_characters: string[];
  event_id: string;
  event_stage: number;
  event_stage_labels: string[];
  offset: number;
  size: number;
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
    event_stages: Array<{ event_id: string; event_name: string; min_stage: number; max_stage: number }>;
    event_results: Array<{ event_id: string; event_name: string; stage: number; result: string }>;
  };
  required_characters: string[];
  forbidden_characters: string[];
  character_locations: Array<{ character_name: string; location_keyword: string }>;
  character_states: Array<{ character_name: string; stat: string; min_value: number | null; max_value: number | null }>;
  character_relations: Array<{ char_a: string; char_b: string; relation: 'affection'|'hostility'|'trust'|'fear'; min_value: number | null; max_value: number | null }>;
  character_actions: Record<string, { background?: string; values?: string; restrictions?: string; desires?: string; abilities?: string; trauma?: string }>;
  world_state: { era?: string; period?: string; date?: string; time_of_day?: string; region?: string; place?: string };
}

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


// types/game.ts

export interface CharState {
  goals: string;
  plans: string;
  tasks: string;
  location: { region: string; place: string };
  appearance: { outfit: string; hair: string };
  emotion: { 희: number; 노: number; 애: number; 락: number };
  mental: { 평온: number; 이성: number; 의지: number };
  physical: { 체력: number; 피로: number; 부상: number };
  relationships: Record<string, { 호의: number; 악의: number; 신뢰: number; 두려움: number }>;
  revealed_secrets: string[];
}

export type CharStatesMap = Record<string, CharState>;

export interface WorldState {
  current_time: { year: string; date: string; day_of_week: string; time_period: string };
  current_site: { region: string; place: string };
  events: Record<string, { stage: number; stage_summaries: string[]; similarity: number }>;
  active_event_ids: string[];
  finished_event_ids: string[];
  possible_event_ids: string[];
}

export interface CharacterOnScene {
  character_id: string;
  index: number;
  current_state: { mood: string; outfit: string; position: string; position_index: number };
  image_url: string | null;
}

export interface Choice {
  id: number;
  text: string;
  is_custom: boolean;
  choice_type: 'conservative' | 'progressive' | 'move' | 'custom' | null;
  estimated_change: number | null;
  estimated_risk: number | null;
}

export interface BgmHint {
  track_type: 'event' | 'character' | 'place' | 'situation' | 'theme';
  url: string;
  action: 'play' | 'stop';
}

export interface SceneResponse {
  scene_id: string;
  status: 'ready' | 'processing' | 'error';
  situation: string;
  dialogue: string;
  characters_on_scene: CharacterOnScene[];
  choices: Choice[];
  outcome_description: string | null;
  ai_understood: string | null;
  background_image_url: string | null;
  coin_spent: number;
}

export interface StartGameResponse {
  session_id: string;
  slot: number;
  is_new: boolean;
  first_scene: SceneResponse | null;
  char_states: CharStatesMap;
  debug: { world_state: WorldState };
}

export interface NextSceneResponse extends SceneResponse {
  coin_spent: number;
  coin_balance: number;
  should_show_rating: boolean;
  turn_count: number;
  char_states: CharStatesMap;
  bgm_hint: BgmHint | null;
  sfx_hints: string[];
  tts_configs: Array<{ character_id: string; text: string }>;
  debug: { world_state: WorldState };
}
```

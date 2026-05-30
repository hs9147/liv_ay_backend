# 프론트엔드 작업지시서 — 세션 ID 기반 게임플레이 v2.7

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`
> 작성일: 2026-05-30

---

## 1. 개요

게임 세션 키가 `{uid}_{contentId}` → **UUID(`session_id`)** 로 변경됩니다.

- 한 유저가 같은 콘텐츠에 **여러 세션**을 가질 수 있습니다.
- 게임 시작은 항상 **새로운 세션**을 생성합니다 (이어하기 없음).
- 이어하기는 세션 목록에서 원하는 세션을 선택해 `session_id`를 사용합니다.

---

## 2. 변경된 API

### 2-1. 게임 시작 `POST /api/v1/game/start`

**Request 변경 사항: `force_new` 필드 제거**

```ts
// 기존
interface GameStartRequest {
  content_id: string;
  slot: number;       // 1~10
  force_new: boolean; // ← 제거됨
}

// 변경 후
interface GameStartRequest {
  content_id: string;
  slot: number;       // 1~10
}
```

항상 새 세션이 생성됩니다.

**Response (변경 없음):**
```ts
interface GameStartResponse {
  session_id: string;  // 이후 모든 요청에 사용할 UUID
  slot: number;
  is_new: true;        // 항상 true
  first_scene: GameScene;
  char_states: Record<string, object>;
  debug: { world_state: object };
}
```

슬롯이 가득 찬 경우 `409 Conflict` 반환.

---

### 2-2. 다음 장면 `POST /api/v1/game/next`

**Request 변경 사항: `content_id` 필드 제거**

```ts
// 기존
interface GameNextRequest {
  session_id: string;
  content_id: string; // ← 제거됨
  choice_id?: number;
  custom_text?: string;
}

// 변경 후
interface GameNextRequest {
  session_id: string;
  choice_id?: number;
  custom_text?: string;
}
```

`content_id`는 서버가 세션 문서에서 직접 조회합니다.

---

### 2-3. 힌트 `POST /api/v1/game/hint`

**Request 변경 사항: `content_id` 필드 제거**

```ts
// 기존
interface HintRequest {
  session_id: string;
  content_id: string; // ← 제거됨
  choice_id: number;
}

// 변경 후
interface HintRequest {
  session_id: string;
  choice_id: number;
}
```

---

### 2-4. 게임 종료 `POST /api/v1/game/end`

**Request 변경 사항: `content_id` 필드 제거**

```ts
// 기존
interface EndGameRequest {
  session_id: string;
  content_id: string; // ← 제거됨
}

// 변경 후
interface EndGameRequest {
  session_id: string;
}
```

---

### 2-5. 세션 삭제 `DELETE /api/v1/game/sessions/{session_id}`

**URL 변경 사항: `{content_id}` → `{session_id}`**

```
// 기존
DELETE /api/v1/game/sessions/{content_id}

// 변경 후
DELETE /api/v1/game/sessions/{session_id}
```

`session_id`를 소유하지 않은 유저가 요청하면 `403 Forbidden`.

---

### 2-6. 세션 목록 `GET /api/v1/game/sessions` (변경 없음)

```ts
interface SessionInfo {
  slot: number;
  session_id: string;
  content_id: string;
  content_title: string;
  turn_count: number;
  updated_at: string | null;
}
```

---

## 3. 플로우 변경

### 3-1. 신규 게임 시작

```
1. POST /game/start { content_id, slot }
2. 응답에서 session_id 저장
3. 이후 /next, /hint, /end 요청에 session_id만 포함
```

### 3-2. 이어하기

```
1. GET /game/sessions  → 세션 목록 표시
2. 유저가 원하는 세션 선택 → session_id 획득
3. 해당 session_id로 /next 등 요청 (별도 start 불필요)
```

> **이어하기를 위한 `/start` 재호출은 새 세션을 생성합니다.**  
> 이어하기는 반드시 `GET /sessions` 목록에서 `session_id`를 사용하세요.

### 3-3. 슬롯 관리

- 슬롯 한도 초과 시 `/start`에서 `409 Conflict` 반환
- 불필요한 세션은 `DELETE /sessions/{session_id}`로 삭제

---

## 4. 구현 우선순위

1. **필수**
   - [ ] `GameStartRequest`에서 `force_new` 제거
   - [ ] `GameNextRequest`, `HintRequest`, `EndGameRequest`에서 `content_id` 제거
   - [ ] `DELETE /sessions/{session_id}` URL 업데이트

2. **필수**
   - [ ] 이어하기 UI: `/start` 대신 세션 목록(`GET /sessions`)에서 `session_id` 선택
   - [ ] 슬롯 한도 초과(409) 처리 — 세션 삭제 유도

3. **선택**
   - [ ] 세션 목록에 콘텐츠 커버 이미지 표시
   - [ ] 세션별 플레이 시간 표시 (`updated_at` 활용)

# 프론트엔드 작업지시서 — 멀티플레이 큐 상태 v2.7

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`
> 작성일: 2026-05-29

---

## 1. 개요

v2.7부터 멀티플레이 턴 처리가 **큐(turn_queue) 기반**으로 변경됩니다.  
프론트엔드는 SSE 스트림으로 room 전체 상태를 수신하며, `turn_queue` 필드를 파싱해 **"누가 제출했는지"**, **"언제 처리가 시작되는지"** 를 UI에 표시합니다.

---

## 2. 실시간 상태 수신

### SSE 연결

```
GET /api/v1/multi/room/{instance_id}/stream
Authorization: Bearer {token}
```

- Firestore `multiInstances/{instance_id}` 문서 변경 시 **전체 room 상태**를 push
- 30초마다 `: keepalive` 전송 (연결 유지용, 무시)
- 재연결 시 즉시 현재 상태 수신

### 수신 데이터 구조 (관련 필드만)

```ts
interface RoomState {
  status: 'waiting' | 'active' | 'paused' | 'ended';
  game_mode: 'sync' | 'async';
  turn_queue: QueueItem[];          // 큐 상태
  parties: Record<string, Party>;   // 파티별 상태
  room_players: Record<string, RoomPlayer>;
  individual_activity_allowed: boolean;
  temp_solo_allowed: boolean;
}

interface QueueItem {
  actor_id: string;          // party_id (동기) 또는 uid (비동기/솔로)
  actor_type: 'party' | 'solo';
  submitted_at: string;      // ISO datetime
  members_actions: Array<{
    uid: string;
    character_id: string | null;
    choice_text: string | null;
  }>;
}

interface Party {
  party_id: string;
  status: 'active' | 'paused';
  turn_count: number;
  current_scene: Scene | null;      // status: 'ready' | 'processing' | 'error'
  timer_state: TimerState;
  members: Record<string, PartyMember>;
}

interface PartyMember {
  uid: string;
  character_id: string | null;
  status: 'active' | 'solo' | 'left' | 'expelled' | 'ai_controlled';
  action_submitted: boolean;        // 이번 턴 제출 여부
  submitted_action: { choice_id: number | null; custom_text: string | null } | null;
}
```

---

## 3. 큐 상태 표시 — 모드별

### 3-1. 비동기 모드 (`game_mode: "async"`)

제출 즉시 처리되므로 큐는 **처리 중 1개** 또는 **비어 있음** 상태입니다.

| 상태 | 표시 |
|---|---|
| `turn_queue.length === 0` | 모든 처리 완료, 입력 대기 중 |
| `turn_queue.length > 0` | 처리 중 (spinner) |
| `current_scene.status === 'processing'` | 내 씬 생성 중 |

**입력 가능 조건**: `current_scene.status === 'ready'` AND 내 `action_submitted === false`

```ts
function canSubmit(myUid: string, party: Party): boolean {
  const me = party.members[myUid];
  return (
    party.current_scene?.status === 'ready' &&
    me?.action_submitted === false &&
    (me?.status === 'active' || me?.status === 'solo')
  );
}
```

---

### 3-2. 동기 모드 (`game_mode: "sync"`)

**파티 내** 모든 ACTIVE 멤버가 제출해야 큐에 파티 단위로 적재됩니다.  
**방 전체** 모든 파티가 큐에 적재되어야 처리가 시작됩니다.

#### 큐 진행 단계

```
[파티 내 대기]           [방 전체 대기]           [처리 중]
 일부 멤버만 제출  →  전 파티가 큐에 적재  →  씬 생성 중
```

#### 파티 내 제출 현황

```ts
function getPartySubmitStatus(party: Party) {
  const activeMembers = Object.values(party.members)
    .filter(m => m.status === 'active');
  const submitted = activeMembers.filter(m => m.action_submitted);
  return {
    total: activeMembers.length,
    submitted: submitted.length,
    waiting: activeMembers.filter(m => !m.action_submitted).map(m => m.uid),
  };
}
```

#### 방 전체 큐 현황

```ts
function getRoomQueueStatus(room: RoomState) {
  const activePartyIds = Object.keys(room.parties).filter(pid =>
    Object.values(room.parties[pid].members)
      .some(m => m.status === 'active')
  );
  const queuedIds = new Set(room.turn_queue.map(item => item.actor_id));
  return {
    total: activePartyIds.length,
    queued: activePartyIds.filter(pid => queuedIds.has(pid)).length,
    waiting: activePartyIds.filter(pid => !queuedIds.has(pid)),
  };
}
```

---

## 4. UI 구성 가이드

### 4-1. 동기 모드 턴 대기 화면

```
┌─────────────────────────────────────┐
│  [파티 A]  제출 완료 ✓               │  ← turn_queue에 party_A 있음
│  [파티 B]  2/3 제출 (홍길동 대기 중)  │  ← turn_queue에 없음, 내부 2/3 제출
│  [파티 C]  처리 중... ⟳              │  ← current_scene.status='processing'
└─────────────────────────────────────┘
        전체 처리까지 1개 파티 대기 중
```

### 4-2. 내 파티 입력 UI

```
[선택지 버튼들]                           ← action_submitted=false 일 때 활성

[제출 완료]                               ← action_submitted=true, 동기 대기 중
 다른 파티원 대기 중: 홍길동

[씬 생성 중...]                           ← current_scene.status='processing'
```

### 4-3. 솔로 모드 (`member.status === 'solo'`)

- 솔로 멤버는 파티 턴과 **독립적으로** 행동 제출 가능
- 제출 즉시 처리 (동기 모드에서도 개별 처리)
- `solo_scenes/{uid}` sub-collection에서 솔로 씬 별도 수신 필요

```
GET /api/v1/multi/{instance_id}/solo-scene
Authorization: Bearer {token}
```

> **주의**: 솔로 씬은 SSE room 스트림에 포함되지 않습니다. 별도 폴링 또는 sub-collection 리스너 필요.

---

## 5. 행동 제출 API

```
POST /api/v1/multi/{instance_id}/party/{party_id}/next
Authorization: Bearer {token}
Content-Type: application/json
```

```ts
interface ActionSubmitRequest {
  choice_id?: number;      // 선택지 ID
  custom_text?: string;    // 직접 입력 (10💰)
}
```

**응답:**

```ts
// 즉시 처리된 경우 (비동기 또는 동기 트리거됨)
interface SceneResponse {
  scene_id: string;
  situation: string;
  dialogue: any;
  choices: Choice[];
  turn_count: number;
  waiting: false;
}

// 대기 중 (동기 모드, 아직 미처리)
interface WaitingResponse {
  waiting: true;
  message: string;  // "다른 파티원의 행동을 기다리는 중..." 또는 "다른 파티의 행동을 기다리는 중..."
}
```

---

## 6. 에러 처리

| 상태코드 | 의미 | 처리 |
|---|---|---|
| 400 | 보석/코인 부족 (`"Insufficient coin balance"`) | 충전 유도 |
| 400 | 게임 미활성 | 화면 새로고침 |
| 403 | 권한 없음 | 무시 |

---

## 7. `individual_activity_allowed` 환경

`room.individual_activity_allowed === true`이면:

- 파티/솔로별로 **독립된 사건**을 진행
- 각 파티의 `current_scene`이 서로 다른 사건 기반으로 생성됨
- UI에서 **내 파티의 current_scene만** 표시 (다른 파티 씬 표시 불필요)
- `temp_solo_allowed === true`이면 솔로 전환 버튼 활성화

---

## 8. 구현 우선순위

1. **필수**
   - [ ] SSE 연결 및 `turn_queue` 파싱
   - [ ] 비동기 모드: `action_submitted` 기반 입력 잠금/해제
   - [ ] 동기 모드: 파티 내 제출 현황 표시 (`N/M 제출`)
   - [ ] `current_scene.status === 'processing'` 로딩 표시

2. **필수 (동기)**
   - [ ] 방 전체 큐 현황 표시 (파티별 제출 완료 여부)
   - [ ] 씬 수신 후 입력 UI 초기화

3. **선택**
   - [ ] 솔로 씬 별도 수신 (sub-collection 리스너)
   - [ ] `individual_activity_allowed` 환경에서 파티별 사건 표시

# 프론트엔드 작업지시서 — 멀티플레이 (Room/Party) 구현

> **작성일:** 2026-06-12
> **대상 레포:** `hs9147/liv_ay_frontend`
> **관련 백엔드 브랜치:** `claude/dialog-choice-flow-check-on5n38`
> **참고:** `docs/HANDOVER_v2.0.md` (백엔드 구조 상세), 본 문서는 프론트 구현 관점의 통합 가이드

---

## 1. 개념 구조

```
Room (multiInstances/{instance_id})
  ├─ room_code          ← 6자리 초대 코드
  ├─ room_players        ← 방 전체 참가자 (uid → {nickname, party_id, ...})
  ├─ layer2_state         ← 모든 파티가 공유하는 세계/이벤트 상태
  └─ parties: { party_id → Party }
       ├─ current_scene    ← AI 원문 (character_id 기준, 표시용 아님)
       ├─ display_scene    ← 화면 표시용 치환본 ★프론트는 이걸 구독★
       ├─ timer_state       ← 파티별 독립 턴 타이머
       ├─ active_votes
       └─ members: { uid → PartyMember }
```

- **Room**: 콘텐츠 1개를 같이 플레이하는 방. `max_players`(1~10)명까지 입장 가능. `room_code`로 초대.
- **Party**: Room 내 소그룹. `party_size_limit`(1~5)명. AI 씬 생성·턴 타이머가 파티 단위로 독립.
- 입장 직후에는 `room_players[uid].party_id == null` (파티 미소속).
- `layer2_state`(세계 상태)는 Room 전체에서 공유되지만, 씬(scene)은 파티별로 별도 생성된다.

---

## 2. 전체 플로우

```
방 생성/입장 (room/create, room/join/code/{code}, room/{id}/join)
   ↓
파티 생성/합류 (party/create, party/{id}/join, party/{id}/leave, party/{id}/solo)
   ↓
캐릭터 선택 (party/{id}/character)  ※ character_selection == "player"인 방만
   ↓
방장이 게임 시작 (room/{id}/start)  → 모든 파티에 첫 씬 생성
   ↓
┌─ 턴 루프 ────────────────────────────────────────────────┐
│ SSE/폴링으로 display_scene 수신 → 화면 렌더링                │
│ 선택지 클릭 또는 커스텀 행동 입력 → party/{id}/next 호출       │
│ sync 모드: 파티원 전원 제출 대기 ("waiting": true)            │
│ async 모드: 즉시 처리                                        │
│ 타임아웃 시 party/{id}/timeout 호출 (클라이언트 타이머 만료 시) │
└──────────────────────────────────────────────────────────┘
   ↓ (병행)
투표 (vote/expel/{target_uid}, vote/{vote_id})
채팅/DM (party/{id}/chat, dm/{target_uid})
```

---

## 3. 실시간 동기화 — SSE + display_scene ★중요★

### 3.1 구독 방법

```
GET /api/v1/multi/room/{instance_id}/stream     (SSE)
→ data: {MultiInstance JSON}\n\n   (Room 문서 변경마다 전체 문서 push)
```

- Firestore `multiInstances/{instance_id}` 문서에 변경이 생길 때마다 **문서 전체**가 push된다 (부분 diff 아님).
- 30초마다 `: keepalive\n\n` 전송 (커넥션 유지용, 무시해도 됨).
- `datetime` 필드는 ISO8601 문자열로 직렬화되어 내려온다.
- 최초 진입 시에는 `GET /api/v1/multi/room/{instance_id}`로 동일한 모양의 스냅샷을 먼저 받아 초기 렌더링 후, SSE로 갱신을 수신하는 패턴을 권장.

### 3.2 current_scene vs display_scene — 반드시 display_scene을 사용할 것

같은 `parties.{party_id}` 안에 두 개의 씬 필드가 함께 내려온다:

| 필드 | 내용 | 프론트 사용 여부 |
|------|------|------------------|
| `current_scene` | AI가 생성한 **원문**. situation/dialogue/choices/outcome_description 안의 인물 지칭이 모두 `char_xxxxxxxx` / `temp_xxxxxxxx` 형태의 **character_id**로 되어 있음 | ❌ 화면에 직접 표시하지 말 것 (TTS speaker 매핑 등 내부용 원문이 필요한 경우가 아니면 사용 안 함) |
| `display_scene` | `current_scene`과 **동일한 구조**이되, 인물 지칭이 모두 **표시용 텍스트로 치환**된 버전 | ✅ situation/dialogue/choices/outcome_description **렌더링에 항상 이걸 사용** |

`display_scene`의 치환 규칙:

| character_id 종류 | 치환 결과 |
|---|---|
| 플레이어가 조작 중인 캐릭터 (`party.members[uid].character_id`) | 해당 플레이어의 **닉네임** (`room_players[uid].nickname`) |
| 일반 NPC | 관계 상태의 현재 **호칭** (최초값 "그"/"그녀", AI가 이름 공개·관계 변화에 따라 갱신) |
| 단역(temp_*) 캐릭터 | `temp_role.role_hint`(역할, 예: "여종업원") 또는 대명사 |

- 조사(은/는, 이/가, 을/를, 과/와, 으로/로)는 치환된 단어의 받침 유무에 맞게 서버에서 자동 보정되어 있다. 프론트에서 추가 조사 처리는 불필요.
- `display_scene.choices[i].text`도 동일하게 치환되어 있으므로 선택지 버튼 텍스트는 `display_scene.choices`를 그대로 사용.
- `display_scene`은 `current_scene`과 **동일한 키 구조**(`situation`, `dialogue`, `choices`, `outcome_description`, `characters_on_scene`, `background_image_url`, `bgm_hint`, `sfx_hints`, `tts_configs`, `scene_id`, `status` 등)를 갖는다. 위 4개 텍스트 필드만 치환되고 나머지는 동일.
- 솔로 행동(`solo_scenes/{uid}` 서브컬렉션)도 동일하게 `scene` / `display_scene` 두 필드를 가진다.

### 3.3 씬 상태(`status`)

`current_scene.status` / `display_scene.status` 값:

| 값 | 의미 | 프론트 처리 |
|---|---|---|
| `processing` | AI 생성 중 (situation/dialogue 등 필드 없음) | 로딩 인디케이터 표시 |
| `ready` | 생성 완료 | 씬 렌더링 |
| `error` | 생성 실패 | 오류 메시지 + 재시도 옵션 (행동 재제출 등) |

---

## 4. API 엔드포인트

### 4.1 Room

```
POST   /api/v1/multi/room/create
Body: {
  content_id: string,
  game_mode: "sync" | "async" = "sync",
  turn_time_limit: int = 0,          // 0 = 제한 없음 (초 단위)
  timeout_change: "none" | ... = "none",
  max_players: int = 4,              // 1~10
  party_size_limit: int = 4,         // 1~5
  allow_late_join: bool = false,
  allow_party_change: bool = true,
  character_selection: "player" | "random" = "player",
  character_selection_public: bool = true
}
→ { instance_id, room_code, party_id }

GET    /api/v1/multi/room/content/{content_id}
→ { rooms: [MultiInstance, ...] }   // status == "waiting"인 공개 방 목록 (최신 20개)

GET    /api/v1/multi/room/{instance_id}
→ MultiInstance   // 전체 Room 스냅샷 (current_scene/display_scene 포함)

POST   /api/v1/multi/room/join/code/{room_code}
→ { instance_id }

POST   /api/v1/multi/room/{instance_id}/join
→ { instance_id }

POST   /api/v1/multi/room/{instance_id}/start
→ { status: "active", party_count: int }   // 방장만 호출 가능

GET    /api/v1/multi/room/{instance_id}/stream      (SSE, 3.1 참고)
```

### 4.2 Party

```
POST   /api/v1/multi/{instance_id}/party/create
→ { party_id }

POST   /api/v1/multi/{instance_id}/party/{party_id}/join
→ { party_id, status: "joined" }              // 파티에 활성 멤버가 없으면 즉시 합류
  | { vote_id, status: "pending" }            // 기존 멤버가 있으면 합류 투표 발의

POST   /api/v1/multi/{instance_id}/party/{party_id}/leave
→ { status: "left" }

POST   /api/v1/multi/{instance_id}/party/{party_id}/solo
→ { status: "solo" | "active" }   // temp_solo_allowed 콘텐츠에서만 사용 가능 (토글)

POST   /api/v1/multi/{instance_id}/party/{party_id}/character
Body: { character_id: string }
→ { character_id }
// character_selection == "player"인 방에서만 사용. 같은 파티 내 중복 선택 불가.
```

### 4.3 Vote

```
POST   /api/v1/multi/{instance_id}/party/{party_id}/vote/expel/{target_uid}
→ { vote_id }

POST   /api/v1/multi/{instance_id}/party/{party_id}/vote/{vote_id}
Body: { response: "agree" | "reject" | "abstain" }
→ { status: "pending", pending_count: int }
  | { status: "approved" | "rejected", ... }
```

투표 상세 로직(만료/판정 규칙)은 `docs/HANDOVER_v2.0.md` "투표 생명주기" 섹션 참고. 투표 상태는 `parties.{party_id}.active_votes`에서 SSE로 실시간 확인 가능.

### 4.4 Game Action

```
POST   /api/v1/multi/{instance_id}/party/{party_id}/next
Body: { choice_id?: int, custom_text?: string }   // 둘 중 하나
→ { waiting: true, message: string }
  | { ...scene fields, display_scene: {...}, turn_count: int, waiting: false, is_solo?: true }

POST   /api/v1/multi/{instance_id}/party/{party_id}/timeout
→ { waiting?: bool, ... } | { paused: true, consecutive_no_response: int } | { skipped: true }
```

- `choice_id`는 직전 `display_scene.choices[].id` 값을 그대로 전달.
- `custom_text`는 자유 행동 입력 시 사용.
- **sync 모드**: 파티원 전원이 제출해야 다음 씬이 생성된다. 아직 미완료면 `{"waiting": true}`만 받고, 실제 씬은 다른 파티원의 제출 완료 후 **SSE를 통해** `parties.{party_id}.display_scene`로 전달된다.
- **async 모드**: 제출 즉시 해당 파티의 씬이 생성되어 응답에 포함된다.
- 응답에 포함된 `display_scene`은 SSE로 받게 될 `parties.{party_id}.display_scene`(또는 솔로의 경우 `solo_scenes/{uid}.display_scene`)과 동일한 내용이다. 응답을 직접 써도 되고, SSE 갱신을 기다려도 된다.
- `timeout`은 클라이언트 측 턴 타이머(`turn_time_limit`)가 만료됐을 때 호출. 누군가 이미 제출했다면 그 행동으로 처리되고, 전원 미제출이면 `consecutive_no_response`가 증가하며 3회 연속 시 파티가 `paused` 상태가 된다.

### 4.5 Chat

```
POST   /api/v1/multi/{instance_id}/party/{party_id}/chat
Body: { content: string }
→ ChatMessage

GET    /api/v1/multi/{instance_id}/party/{party_id}/chat?limit=50&before_id=
→ { messages: [ChatMessage, ...] }

POST   /api/v1/multi/{instance_id}/dm
Body: { target_uid: string, content: string }
→ ChatMessage

GET    /api/v1/multi/{instance_id}/dm/{target_uid}?limit=50
→ { messages: [ChatMessage, ...] }
```

`ChatMessage` 형태:
```json
{
  "message_id": "string",
  "sender_uid": "string",
  "sender_nickname": "string",
  "content": "string",
  "type": "party" | "dm",
  "party_id": "string | null",
  "target_uid": "string | null",
  "sent_at": "ISO8601"
}
```

채팅은 SSE에 포함되지 않으므로 별도 폴링 또는 `GET .../chat`을 주기적으로 호출해 갱신.

---

## 5. 데이터 모델 요약

```ts
interface MultiInstance {
  instance_id: string;
  room_code: string;
  content_id: string;
  host_uid: string;
  status: "waiting" | "active" | "paused" | "ended";
  game_mode: "sync" | "async";
  turn_time_limit: number;          // 0 = 무제한 (초)
  timeout_change: string;
  max_players: number;
  party_size_limit: number;
  allow_late_join: boolean;
  allow_party_change: boolean;
  character_selection: "player" | "random";
  character_selection_public: boolean;
  room_players: Record<string, RoomPlayer>;
  parties: Record<string, Party>;
  layer2_state: object;             // 프론트에서 직접 사용 안 함
}

interface RoomPlayer {
  uid: string;
  nickname: string;
  party_id: string | null;
  joined_at: string | null;
}

interface Party {
  party_id: string;
  status: "active" | "paused" | "ended";
  turn_count: number;
  consecutive_no_response: number;
  current_scene: Scene | null;      // 원문 — 화면 표시에 사용하지 않음
  display_scene: Scene | null;      // ★화면 표시용★
  timer_state: TimerState;
  members: Record<string, PartyMember>;
  active_votes: Record<string, PartyVote>;
}

interface PartyMember {
  uid: string;
  character_id: string | null;
  status: "active" | "solo" | "left" | "expelled" | "ai_controlled";
  action_submitted: boolean;
  submitted_action: { choice_id?: number; custom_text?: string } | null;
}

interface Scene {
  scene_id: string;
  status: "ready" | "processing" | "error";
  situation: string;
  dialogue: string;
  outcome_description: string | null;
  choices: { id: number; text: string; is_custom: boolean; choice_type?: string; estimated_change?: number; estimated_risk?: number }[];
  characters_on_scene: { character_id: string; index: number; current_state: object; image_url?: string }[];
  background_image_url: string | null;
  bgm_hint: { track_type: string; url: string; action: "play" | "stop" } | null;
  sfx_hints: object[];
  tts_configs: object[];
  coin_spent: number;
}

interface TimerState {
  is_paused: boolean;
  turn_started_at: string | null;   // ISO8601
  elapsed_before_pause: number;
  paused_at: string | null;
}

interface PartyVote {
  vote_id: string;
  type: "expel" | "join";
  target_uid: string;
  proposer_uid: string;
  proposed_at_turn: number;
  responses: Record<string, "agree" | "reject" | "abstain" | "pending">;
  status: "pending" | "approved" | "rejected";
}
```

---

## 6. 화면별 구현 요구사항

### 6.1 로비 / 방 목록
- `GET /multi/room/content/{content_id}`로 대기 중인 공개 방 목록 표시 (방장 닉네임, 현재 인원/`max_players`, `game_mode`).
- "방 만들기" → `POST /multi/room/create` 옵션 폼 (인원, 파티 크기, 동기/비동기, 캐릭터 선택 방식 등).
- "코드로 입장" → `POST /multi/room/join/code/{room_code}`.

### 6.2 대기실 (Room, status == "waiting")
- SSE로 `room_players`, `parties` 변화 실시간 반영.
- 파티 생성/합류/탈퇴/솔로 토글 UI.
- `character_selection == "player"`이면 파티별 캐릭터 선택 UI 노출 (다른 파티원이 선택한 캐릭터는 비활성화).
- 합류 투표(`PartyVote`, type=`join`)가 `active_votes`에 생기면 파티원에게 동의/거부/기권 UI 표시.
- 방장에게만 "게임 시작" 버튼 노출 (`POST /multi/room/{instance_id}/start`).

### 6.3 게임 플레이 화면 (Room, status == "active")
- `parties.{my_party_id}.display_scene`을 구독해 situation/dialogue/배경 이미지/BGM/선택지를 렌더링. (`current_scene`은 사용하지 않음)
- `display_scene.status == "processing"`이면 로딩 표시, `choices`/`situation` 등은 비어있을 수 있음.
- 선택지 클릭 또는 자유 입력 → `POST .../next`. 응답이 `{"waiting": true}`이면 "다른 파티원의 행동을 기다리는 중..." 표시 후 SSE 갱신 대기.
- `turn_time_limit > 0`이면 `timer_state` 기준으로 카운트다운 표시. `timer_state.elapsed_seconds()` 계산식은 `TimerState` 모델 참고 (`elapsed_before_pause` + (`is_paused`가 아니면 `now - turn_started_at`)). 타이머 만료 시 `POST .../timeout` 호출.
- 추방 투표 발의(`POST .../vote/expel/{target_uid}`) UI 및 `active_votes`(type=`expel`) 응답 UI.
- 파티 채팅 패널: `GET/POST .../chat`. DM: `GET/POST /dm/...`.

### 6.4 솔로 모드 (`temp_solo_allowed`)
- `toggle_solo`로 `solo` 상태가 되면, 해당 유저는 파티 공용 `display_scene` 대신 `solo_scenes/{uid}` 문서의 `display_scene`을 사용해야 한다.
- 솔로 씬은 SSE(Room 문서 스트림)에 포함되지 않으므로, `solo_scenes/{uid}`를 별도로 구독하거나 `POST .../next` 응답(`is_solo: true`)을 직접 사용해 갱신.

---

## 7. 체크리스트

- [ ] 방 생성/목록/코드 입장/ID 입장 화면 구현
- [ ] 대기실: 파티 생성/합류/탈퇴/솔로 토글, 캐릭터 선택, 합류 투표 UI
- [ ] 방장 게임 시작 버튼 (`room/{id}/start`)
- [ ] `room/{id}/stream` SSE 구독 + 초기 스냅샷(`GET room/{id}`) 병행
- [ ] **씬 렌더링은 `display_scene` 사용** (`current_scene` 미사용)
- [ ] `display_scene.status`(`processing`/`ready`/`error`)별 UI 분기
- [ ] 선택지/자유 행동 제출 (`party/{id}/next`), `waiting: true` 처리
- [ ] sync/async 모드별 응답 처리 차이 반영
- [ ] 턴 타이머 표시 + 만료 시 `party/{id}/timeout` 호출
- [ ] 추방 투표 발의/응답 UI
- [ ] 파티 채팅 + DM 화면
- [ ] 솔로 모드: `solo_scenes/{uid}.display_scene` 별도 처리 (해당 콘텐츠인 경우)

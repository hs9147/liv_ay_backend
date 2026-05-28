# Liv-ay 백엔드 핸드오버 문서 — v2.0

> **브랜치:** `claude/multiplayer-v2-party-system-n3wAZ`
> **작성일:** 2026-05-20
> **커버 범위:** v2.0 멀티플레이 Room/Party 시스템

---

## v2.0 — 멀티플레이 파티 시스템

### 개념 구조

```
multiInstance (Room, max_players: 1-10)
  ├─ layer2_state          ← 모든 파티가 공유하는 세계/이벤트 상태
  ├─ room_players          ← 방 전체 참가자 (파티 미소속 포함)
  └─ parties map
       ├─ party_A (party_size_limit: 1-5)
       │   ├─ current_scene       ← 파티 전용 AI 응답
       │   ├─ timer_state         ← 파티별 독립 타이머
       │   ├─ active_votes
       │   └─ members: {uid → PartyMember}
       └─ party_B ...
```

- **Room**: 콘텐츠 인스턴스. `max_players`(1-10)명 수용. `room_code`(6자리)로 초대.
- **Party**: Room 내 소그룹. `party_size_limit`(1-5)명. AI 응답·타이머 독립.
- **파티 미소속 상태**: Room 입장 후 `room_players[uid].party_id = null`.
- **공유 world state**: `layer2_state`는 단일. 파티 행동 결과가 전체 세계 상태에 반영됨.

### 신규 파일

| 파일 | 내용 |
|------|------|
| `app/models/party.py` | 멀티플레이 전체 Pydantic 모델 |
| `app/services/party_service.py` | Room/Party 생성·관리·행동 제출·AI 씬 생성 |
| `app/services/chat_service.py` | 파티 채팅 및 1:1 DM |
| `app/routes/multi.py` | 멀티플레이 REST 엔드포인트 + SSE 스트림 |

### 수정 파일

| 파일 | 내용 |
|------|------|
| `app/main.py` | `multi` 라우터 등록 (`/api/v1` prefix) |
| `app/models/content.py` | `GameMode` 주석 수정 (SYNC=동기식/턴제, ASYNC=비동기식/실시간) |
| `firestore.indexes.json` | `multiInstances`, `messages` 복합 인덱스 추가 |
| `requirements.txt` | `sse-starlette==2.1.3` 추가 |

---

## API 엔드포인트

### Room

```
POST   /api/v1/multi/room/create
       Body: { content_id, game_mode, turn_time_limit, max_players, party_size_limit,
               allow_late_join, allow_party_change, character_selection,
               character_selection_public, timeout_change }
       → { instance_id, room_code, ... }

GET    /api/v1/multi/room/content/{content_id}
       → { rooms: [MultiInstance, ...] }

GET    /api/v1/multi/room/{instance_id}
       → MultiInstance

POST   /api/v1/multi/room/join/code/{room_code}
       → { instance_id, ... }

POST   /api/v1/multi/room/{instance_id}/join
       → { instance_id, ... }

POST   /api/v1/multi/room/{instance_id}/start
       → { status: "active" }

GET    /api/v1/multi/room/{instance_id}/stream      ← SSE
       → text/event-stream: data: {MultiInstance JSON}\n\n
```

### Party

```
POST   /api/v1/multi/{instance_id}/party/create
       → { party_id, ... }

POST   /api/v1/multi/{instance_id}/party/{party_id}/join
       → { vote_id, ... } | { joined: true }

POST   /api/v1/multi/{instance_id}/party/{party_id}/leave
       → { left: true }

POST   /api/v1/multi/{instance_id}/party/{party_id}/solo
       → { status: "solo" | "active" }

POST   /api/v1/multi/{instance_id}/party/{party_id}/character
       Body: { character_id }
       → { character_id }
```

### Vote

```
POST   /api/v1/multi/{instance_id}/party/{party_id}/vote/expel/{target_uid}
       → PartyVote

POST   /api/v1/multi/{instance_id}/party/{party_id}/vote/{vote_id}
       Body: { response: "agree"|"reject"|"abstain" }
       → PartyVote
```

### Game Action

```
POST   /api/v1/multi/{instance_id}/party/{party_id}/next
       Body: { choice_id?: int, custom_text?: str }
       → { waiting: bool } | { scene: {...} }

POST   /api/v1/multi/{instance_id}/party/{party_id}/timeout
       → { processed: true }
```

### Chat

```
POST   /api/v1/multi/{instance_id}/party/{party_id}/chat
       Body: { content }
       → ChatMessage

GET    /api/v1/multi/{instance_id}/party/{party_id}/chat?limit=50&before_id=
       → { messages: [ChatMessage, ...] }

POST   /api/v1/multi/{instance_id}/dm
       Body: { target_uid, content }
       → ChatMessage

GET    /api/v1/multi/{instance_id}/dm/{target_uid}?limit=50
       → { messages: [ChatMessage, ...] }
```

---

## 모델 (`app/models/party.py`)

```python
class MultiInstance(BaseModel):
    instance_id: str
    room_code: str           # 6자리 초대 코드
    content_id: str
    host_uid: str
    status: InstanceStatus   # waiting | active | paused | ended
    game_mode: str           # sync | async
    turn_time_limit: int     # 0 = 제한 없음
    timeout_change: str      # none | minor | moderate | drastic
    max_players: int         # Room 최대 인원 (1-10)
    party_size_limit: int    # 파티당 최대 인원 (1-5)
    allow_late_join: bool
    allow_party_change: bool
    character_selection: str # player | random
    character_selection_public: bool
    layer2_state: dict        # 공유 세계 상태
    room_players: dict[str, RoomPlayer]
    parties: dict[str, Party]

class Party(BaseModel):
    party_id: str
    status: str              # active | paused | ended
    turn_count: int
    consecutive_no_response: int
    current_scene: Optional[dict]
    current_scene_status: str  # ready | processing | error
    timer_state: TimerState
    members: dict[str, PartyMember]
    active_votes: dict[str, PartyVote]

class PartyMember(BaseModel):
    uid: str
    character_id: Optional[str]
    status: MemberStatus     # active | solo | left | expelled | ai_controlled
    action_submitted: bool
    submitted_action: Optional[dict]

class TimerState(BaseModel):
    is_paused: bool
    turn_started_at: Optional[datetime]
    elapsed_before_pause: float
    paused_at: Optional[datetime]
    
    def elapsed_seconds(self, now: datetime) -> float: ...
```

---

## 주요 로직 흐름

### 게임 시작 (`start_game`)

1. `character_selection="random"` → 파티별 캐릭터 자동 배정 (required_appearance 우선)
2. `layer2_state` 초기화 (콘텐츠 데이터 기반)
3. `asyncio.gather(...)` — 모든 파티에 대해 첫 씬 병렬 생성
4. Firestore 갱신 → SSE로 전원 수신

### sync 모드 행동 처리

```
submitAction(uid) → action_submitted = True
모든 ACTIVE 멤버 제출 여부 확인:
  미완료 → { "waiting": true } 반환
  완료   → pause_timer → AI 씬 생성 → layer2_state 갱신
          → resume_timer + reset_turn_timer → 새 씬 SSE 전송
```

### 투표 생명주기

```
propose_expel(proposer, target):
  active_votes에 추가 (proposer=AGREE, 나머지=PENDING)

매 턴 _process_vote_expiry():
  proposed_at_turn + 2 < current_turn → PENDING → ABSTAIN

_evaluate_vote():
  [expel] REJECT 1명 이상 → REJECTED
          전원 AGREE|ABSTAIN + AGREE 1명 이상 → APPROVED
  [join]  전원 ABSTAIN → REJECTED
          기존멤버 과반수 AGREE → APPROVED
```

### Firestore 경로

| 컬렉션 | 용도 |
|--------|------|
| `multiInstances/{instance_id}` | Room 전체 상태 |
| `instanceChats/{instance_id}/messages/{msg_id}` | 채팅 메시지 |

---

## SSE 스트림 구현 (`app/routes/multi.py`)

Firestore `on_snapshot` 콜백에서 `asyncio.get_running_loop().call_soon_threadsafe(queue.put_nowait, data)` 패턴 사용.
30초 keepalive (`: keepalive\n\n`), 연결 끊기 시 `unsubscribe()` 자동 호출.

```python
async def event_generator():
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    def on_snapshot(doc_snapshot, changes, read_time):
        for doc in doc_snapshot:
            loop.call_soon_threadsafe(queue.put_nowait, _serialize(doc.to_dict()))
    unsubscribe = room_ref.on_snapshot(on_snapshot)
    try:
        while True:
            try:
                data = await asyncio.wait_for(queue.get(), timeout=30.0)
                yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        unsubscribe()
```

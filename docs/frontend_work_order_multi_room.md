# 프론트엔드 작업지시서 — 멀티플레이 (Room · Party · 채팅)

> Base URL: `POST /api/v1/multi`  
> 실시간 동기화: `GET /multi/room/{instance_id}/stream` (SSE, Firestore on_snapshot)

---

## 1. 전체 플로우

```
[호스트]
  POST /multi/room/create
    → instance_id, room_code, party_id 반환
    → SSE 연결 시작

[참여자]
  POST /multi/room/join/code/{room_code}   # 코드 입력
  POST /multi/room/{instance_id}/join      # 직접 ID
    → instance_id 반환
    → SSE 연결 시작

[파티 구성]
  POST /multi/{instance_id}/party/create          # 파티 생성
  POST /multi/{instance_id}/party/{party_id}/join # 파티 합류 신청
    → 기존 파티원이 있으면 투표 발의
    → 과반수 동의 시 자동 합류

[캐릭터 선택] (character_selection == "player"일 때)
  POST /multi/{instance_id}/party/{party_id}/character
    body: { "character_id": "char_xxx" }

[게임 시작] (호스트만)
  POST /multi/room/{instance_id}/start
    → 모든 파티에 첫 장면 병렬 생성
    → SSE로 current_scene 갱신 수신

[게임 진행]
  POST /multi/{instance_id}/party/{party_id}/next
    body: { "choice_id": 0 }  또는  { "custom_text": "..." }
    → sync 모드: 파티원 전원 제출 후 씬 갱신
    → async 모드: 개별 제출 즉시 씬 갱신

[채팅]
  POST /multi/{instance_id}/party/{party_id}/chat   # 파티 채팅
  POST /multi/{instance_id}/dm                      # 1:1 DM
```

---

## 2. SSE 연결

```
GET /api/v1/multi/room/{instance_id}/stream
Authorization: Bearer {token}
Accept: text/event-stream
```

Room 문서 전체가 변경될 때마다 push됩니다. 30초마다 `: keepalive` 전송.

**수신 데이터 형식:**
```json
data: { ...Room 전체 문서... }
```

**클라이언트 처리:**
- `status` 변경: `waiting` → `active` 전환 감지 → 게임 화면 이동
- `parties.{party_id}.current_scene` 변경: 새 씬 표시
- `parties.{party_id}.current_scene.status == "processing"`: 로딩 UI 표시
- `parties.{party_id}.members.{uid}.action_submitted` 변경: 대기 상태 표시
- `parties.{party_id}.active_votes` 변경: 투표 UI 표시
- `room_players` 변경: 참여자 목록 갱신

---

## 3. Room

### 생성

```
POST /multi/room/create
```

**Request:**
```json
{
  "content_id": "cnt_xxx",
  "game_mode": "sync",
  "turn_time_limit": 0,
  "timeout_change": "none",
  "max_players": 4,
  "party_size_limit": 4,
  "allow_late_join": false,
  "allow_party_change": true,
  "character_selection": "player",
  "character_selection_public": true
}
```

| 필드 | 설명 |
|---|---|
| `game_mode` | `"sync"` 전원 제출 후 진행 / `"async"` 개별 즉시 진행 |
| `turn_time_limit` | 0=제한없음, 양수=초 단위 제한 |
| `timeout_change` | `"none"` / `"minor"` / `"moderate"` / `"drastic"` |
| `party_size_limit` | 파티당 최대 인원 (1~5) |
| `allow_late_join` | 게임 시작 후 입장 허용 여부 |
| `allow_party_change` | 게임 중 파티 이동 허용 여부 |
| `character_selection` | `"player"` 직접 선택 / `"random"` 자동 배정 |

**Response:**
```json
{
  "instance_id": "uuid",
  "room_code": "AB1C2D",
  "party_id": "abc12345"
}
```

호스트는 생성 시 자동으로 첫 번째 파티에 배치됩니다.

### 조회

```
GET /multi/room/{instance_id}
GET /multi/room/content/{content_id}   # 콘텐츠별 공개 Room 목록
```

### 입장

```
POST /multi/room/join/code/{ROOM_CODE}   # 6자리 코드 (대문자 변환됨)
POST /multi/room/{instance_id}/join
```

**Response:**
```json
{ "instance_id": "uuid" }
```

입장 후 바로 SSE 연결. 파티 합류는 별도 요청 필요.

---

## 4. Party

### 파티 생성

```
POST /multi/{instance_id}/party/create
```

파티원이 없는 신규 파티 생성. 본인이 자동으로 첫 멤버.

**Response:**
```json
{ "party_id": "abc12345" }
```

### 파티 합류 신청

```
POST /multi/{instance_id}/party/{party_id}/join
```

- 파티에 기존 active 멤버가 없으면 **즉시 합류**
- 기존 멤버가 있으면 **투표 발의** → `active_votes`에 항목 추가 (SSE로 수신)
  - 신청자는 자동 `agree` 처리
  - 기존 멤버 과반수 동의 시 자동 합류

### 파티 탈퇴

```
POST /multi/{instance_id}/party/{party_id}/leave
```

### 솔로 전환 (일시 이탈)

```
POST /multi/{instance_id}/party/{party_id}/solo
```

`temp_solo_allowed == true`인 경우에만 허용. 솔로 상태에서는 개별 씬 진행.

### 캐릭터 선택

```
POST /multi/{instance_id}/party/{party_id}/character
```

```json
{ "character_id": "char_xxx" }
```

`character_selection == "player"`인 경우에만 호출.  
`character_selection_public == true`이면 다른 플레이어가 어떤 캐릭터를 선택했는지 SSE로 확인 가능.

---

## 5. 투표

### 추방 투표 발의

```
POST /multi/{instance_id}/party/{party_id}/vote/expel/{target_uid}
```

### 투표 응답

```
POST /multi/{instance_id}/party/{party_id}/vote/{vote_id}
```

```json
{ "response": "agree" }   // "agree" | "reject" | "abstain"
```

**투표 결과:** 과반수 `agree` → 자동 추방, `reject` 또는 무응답 다수 → 부결.  
결과는 SSE `active_votes` 변경으로 수신.

---

## 6. 게임 시작

```
POST /multi/room/{instance_id}/start
```

호스트만 호출 가능. 모든 파티의 첫 씬을 병렬 생성 후 Room 업데이트.

**SSE로 수신:**
- `status`: `"waiting"` → `"active"`
- 각 파티 `parties.{party_id}.current_scene` 갱신

`character_selection == "random"`이면 게임 시작 시 캐릭터 자동 배정.

---

## 7. 게임 진행

```
POST /multi/{instance_id}/party/{party_id}/next
```

**Request:**
```json
{ "choice_id": 0 }
// 또는
{ "custom_text": "직접 입력한 행동" }
```

**응답 케이스:**

| 케이스 | 응답 |
|---|---|
| sync — 아직 대기 중 | `{ "waiting": true, "message": "다른 파티원의 행동을 기다리는 중..." }` |
| sync / async — 씬 생성 완료 | 새 씬 데이터 (SSE로도 수신됨) |

**sync 모드 흐름:**
```
파티원 A 제출 → waiting: true
파티원 B 제출 → 마지막 제출자 → 씬 생성 → SSE로 전원에게 갱신
```

**async 모드 흐름:**
```
각자 제출 → 즉시 씬 생성 → 본인에게만 응답 + SSE로 Room 갱신
```

**action_submitted 표시:**
- 내가 제출한 뒤 SSE에서 다른 파티원의 `action_submitted` 상태를 보여줌
- `current_scene.status == "processing"` 중에는 로딩 UI 표시

### 타임아웃 처리

```
POST /multi/{instance_id}/party/{party_id}/timeout
```

`turn_time_limit > 0`인 경우, 프론트에서 타이머를 직접 관리하고 만료 시 호출.  
`timer_state.turn_started_at`과 `timer_state.elapsed_before_pause`로 남은 시간 계산:

```
남은 시간 = turn_time_limit - (now - turn_started_at).seconds - elapsed_before_pause
```

---

## 8. 채팅

### 파티 채팅

```
POST /multi/{instance_id}/party/{party_id}/chat
body: { "content": "안녕!" }

GET /multi/{instance_id}/party/{party_id}/chat?limit=50&before_id={msg_id}
```

같은 파티원만 조회 가능. `before_id`로 커서 기반 페이지네이션.

### 1:1 DM

```
POST /multi/{instance_id}/dm
body: { "target_uid": "uid_xxx", "content": "귓속말" }

GET /multi/{instance_id}/dm/{target_uid}?limit=50
```

같은 Room에 있는 누구에게나 DM 가능.

**메시지 구조:**
```json
{
  "message_id": "abc123",
  "sender_uid": "uid_xxx",
  "sender_nickname": "닉네임",
  "content": "내용",
  "type": "party",
  "party_id": "party_id or null",
  "target_uid": "null or uid_xxx",
  "sent_at": "2026-06-02T00:00:00Z"
}
```

---

## 9. Room 문서 구조 (SSE 수신 데이터)

```json
{
  "instance_id": "uuid",
  "room_code": "AB1C2D",
  "content_id": "cnt_xxx",
  "host_uid": "uid_host",
  "status": "waiting | active | paused | ended",
  "game_mode": "sync | async",
  "turn_time_limit": 0,
  "timeout_change": "none",
  "max_players": 4,
  "party_size_limit": 4,
  "allow_late_join": false,
  "allow_party_change": true,
  "character_selection": "player",
  "character_selection_public": true,
  "individual_activity_allowed": false,
  "temp_solo_allowed": false,
  "room_players": {
    "{uid}": {
      "uid": "...",
      "nickname": "...",
      "party_id": "party_id or null",
      "joined_at": "timestamp"
    }
  },
  "parties": {
    "{party_id}": {
      "party_id": "...",
      "status": "active",
      "turn_count": 3,
      "consecutive_no_response": 0,
      "current_scene": { ...씬 데이터... },
      "timer_state": {
        "is_paused": false,
        "turn_started_at": "timestamp",
        "elapsed_before_pause": 0.0,
        "paused_at": null
      },
      "members": {
        "{uid}": {
          "uid": "...",
          "character_id": "char_xxx or null",
          "status": "active | solo | left | expelled | ai_controlled",
          "action_submitted": false,
          "submitted_action": null
        }
      },
      "active_votes": {
        "{vote_id}": {
          "vote_id": "...",
          "type": "expel | join",
          "target_uid": "...",
          "proposer_uid": "...",
          "responses": { "{uid}": "agree | reject | abstain | pending" },
          "status": "pending | approved | rejected"
        }
      }
    }
  },
  "updated_at": "timestamp"
}
```

---

## 10. 게임 모드별 구현 체크리스트

### 공통
- [ ] SSE 연결 (`/room/{instance_id}/stream`) 및 재연결 처리
- [ ] `status: "processing"` 감지 → 씬 로딩 UI
- [ ] 파티원 행동 제출 현황 표시 (`action_submitted`)
- [ ] 타이머 UI (`turn_time_limit > 0`인 경우)

### sync 모드
- [ ] 제출 후 `waiting: true` 응답 처리 → 대기 화면
- [ ] 마지막 파티원 제출 시 씬 갱신 감지 (SSE)

### async 모드
- [ ] 개별 제출 즉시 씬 갱신

### 투표
- [ ] `active_votes` 변경 감지 → 투표 UI 팝업
- [ ] 추방 / 합류 신청 투표 응답 UI

### 개별 행동 모드 (`individual_activity_allowed`)
- [ ] 파티원별 독립 씬 진행 (world_state 공유 안 됨)

### 채팅
- [ ] 파티 채팅 실시간 표시 (폴링 또는 별도 Firestore SDK 리스너)
- [ ] DM 수신 알림

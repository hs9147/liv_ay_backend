# 프론트엔드 작업지시서 — 멀티플레이어

## 개요

최대 10인이 같은 세션에서 하나의 스토리를 함께 진행하는 멀티플레이어 모드입니다.  
실시간 동기화는 **Firestore Stream**으로 처리합니다 — 별도 WebSocket 연결 불필요.

---

## 1. 세션 상태 머신

```
[호스트]  POST /game/start (is_multi: true)
              │
              ▼
         lobby_status: "lobby"   ← 참여자들이 /game/join 으로 입장
              │
[호스트]  POST /game/ready (players >= 2)
              │
              ▼
         lobby_status: "playing"  ← Firestore Stream으로 전원에게 전달
              │
         첫 장면 생성 → current_scene 업데이트
              │
         게임 진행 (POST /game/next)
```

---

## 2. API 명세

### 2-1. 세션 생성 (호스트)

```
POST /api/v1/game/start
Authorization: Bearer {token}
```

**Request**

```json
{
  "content_id": "abc123",
  "slot": 1,
  "is_multi": true
}
```

| 필드 | 설명 |
|---|---|
| `is_multi` | `true` = 멀티 세션 생성 (콘텐츠의 `max_players > 1` 조건 필요) |

**Response — 멀티 세션 (lobby)**

```json
{
  "session_id": "uuid-string",
  "slot": 1,
  "is_new": true,
  "lobby_status": "lobby",
  "host_uid": "uid_of_host",
  "players": ["uid_of_host"],
  "max_players": 4,
  "conflict_resolution": "majority"
}
```

> `lobby_status: "lobby"` 이면 로비 화면을 표시합니다. `session_id`를 참여자에게 공유합니다.

---

### 2-2. 세션 참여 (참여자)

```
POST /api/v1/game/join
Authorization: Bearer {token}
```

**Request**

```json
{
  "session_id": "uuid-string"
}
```

**Response**

```json
{
  "session_id": "uuid-string",
  "lobby_status": "lobby",
  "host_uid": "uid_of_host",
  "players": ["host_uid", "player2_uid"],
  "max_players": 4,
  "content_id": "abc123",
  "content_title": "작품 제목",
  "conflict_resolution": "majority"
}
```

**에러**

| 코드 | 사유 |
|---|---|
| 400 | 싱글 세션 / 이미 시작됨 / 정원 초과 / 이미 참여 중 |
| 403 | 인증 실패 |

---

### 2-3. 게임 시작 (호스트)

```
POST /api/v1/game/ready
Authorization: Bearer {token}
```

**Request**

```json
{
  "session_id": "uuid-string"
}
```

**Response**

```json
{
  "session_id": "uuid-string",
  "lobby_status": "playing",
  "players": ["host_uid", "player2_uid"],
  "first_scene": { ... },
  "char_states": { ... }
}
```

**에러**

| 코드 | 사유 |
|---|---|
| 400 | 2명 미만 / 이미 시작됨 |
| 403 | 호스트가 아님 |

---

### 2-4. 다음 장면 — 대기 응답 추가

싱글과 동일한 엔드포인트이지만, 멀티에서는 다른 플레이어를 기다리는 경우 `status: "waiting"` 응답이 추가됩니다.

```
POST /api/v1/game/next
```

**Response A — 즉시 진행 (기존과 동일)**

```json
{
  "situation": "...",
  "choices": [...],
  "coin_spent": 1,
  "coin_balance": 99,
  ...
}
```

**Response B — 대기 중 (멀티 전용)**

```json
{
  "status": "waiting",
  "message": "다른 플레이어의 제출을 기다리는 중입니다.",
  "coin_spent": 0,
  "coin_balance": 100
}
```

> `status: "waiting"` 응답이 오면 대기 UI를 표시합니다.  
> 장면이 해결되면 Firestore Stream에서 `current_scene` 업데이트를 수신합니다.

---

## 3. Firestore Stream 구독

멀티플레이어의 실시간 동기화는 **`gameSessions/{session_id}` 문서를 Stream 구독**하여 처리합니다.

### 구독 시점

- 호스트: `POST /game/start` 응답 직후
- 참여자: `POST /game/join` 응답 직후

### 감지해야 할 필드 변화

| 필드 | 변화 감지 시 동작 |
|---|---|
| `players` | 로비 화면의 참여자 목록 갱신 |
| `lobby_status` | `"lobby"` → `"playing"` 전환 시 게임 화면으로 이동 |
| `current_scene.status` | `"processing"` 감지 시 로딩 스피너 표시 |
| `current_scene.status` | `"ready"` 감지 시 장면 UI 렌더링 |
| `current_scene.status` | `"error"` 감지 시 오류 안내 표시 |
| `action_queue` | 몇 명이 제출했는지 표시 (선택적 UX) |

### Flutter 예시

```dart
FirebaseFirestore.instance
    .collection('gameSessions')
    .doc(sessionId)
    .snapshots()
    .listen((snapshot) {
  final data = snapshot.data()!;
  final lobbyStatus = data['lobby_status'];
  final sceneStatus = data['current_scene']?['status'];

  if (lobbyStatus == 'playing' && sceneStatus == 'ready') {
    // 장면 렌더링
    renderScene(data['current_scene']);
  } else if (sceneStatus == 'processing') {
    showLoadingSpinner();
  } else if (lobbyStatus == 'lobby') {
    updateLobbyPlayerList(data['players']);
  }
});
```

---

## 4. 충돌 해결 정책 UI

`conflict_resolution` 값에 따라 게임 내 UX가 달라집니다.

| 값 | 표시명 | 설명 |
|---|---|---|
| `"host"` | 호스트 결정 | 호스트가 선택하면 즉시 다음 장면으로 진행 |
| `"majority"` | 다수결 | 전원 제출 후 가장 많은 선택이 확정됨 |
| `"first"` | 선착순 | 가장 먼저 제출한 플레이어의 선택이 확정됨 |

### 정책별 UI 처리

**host (호스트 결정)**
- 참여자: 선택지를 선택하되 "호스트의 선택을 기다리는 중" 안내 표시
- 호스트: 선택 즉시 진행

**majority (다수결)**
- 선택 후 대기 화면: "2/4명 제출 완료" 형태로 제출 현황 표시
- `action_queue` Stream으로 실시간 카운트 갱신 가능

**first (선착순)**
- 선택지 제출 가능한 상태에서 최초 1명만 허용
- 다른 플레이어가 먼저 제출하면 `can_accept_action` 거부 → 403 응답
- 403 수신 시: "다른 플레이어가 먼저 선택했습니다." 안내 후 다음 장면 Stream 대기

---

## 5. 로비 화면

### 5-1. 호스트 화면

```
[ 멀티플레이 로비 ]

콘텐츠: 제목 표시
세션 ID: XXXXXXXX  [복사]    ← 참여자에게 공유
충돌 해결: 다수결
정원: 2 / 4명

참여자 목록:
  ● 호스트닉네임 (나) [호스트]
  ● 참여자닉네임
  ○ 대기 중...
  ○ 대기 중...

[ 게임 시작 ]  ← players >= 2 일 때 활성화
```

- 세션 ID는 공유 가능한 코드로 표시 (또는 딥링크)
- `players` Stream으로 목록 실시간 갱신
- 최소 2명이 되면 "게임 시작" 버튼 활성화

### 5-2. 참여자 화면

```
[ 멀티플레이 로비 ]

콘텐츠: 제목 표시
충돌 해결: 다수결
정원: 2 / 4명

참여자 목록:
  ● 호스트닉네임 [호스트]
  ● 내닉네임 (나)
  ○ 대기 중...
  ○ 대기 중...

호스트가 게임을 시작하면 자동으로 시작됩니다.
```

- `lobby_status` 가 `"playing"` 으로 바뀌면 게임 화면으로 자동 이동

---

## 6. 게임 중 플레이어 표시 (선택적)

게임 진행 중 상단에 참여자 목록과 제출 현황을 표시할 수 있습니다.

```
[ 호스트 ✓ ] [ 참여자A ✓ ] [ 참여자B ... ] [ 참여자C ... ]
```

- `action_queue` 필드를 Stream으로 감시
- 자신의 uid가 `action_queue`에 들어가면 "✓" 표시
- 모두 제출 완료 → loading 표시

---

## 7. 에러 처리

| 상황 | 처리 |
|---|---|
| `/game/next` → 400 "게임이 아직 시작되지 않았습니다." | 로비 화면으로 이동 |
| `/game/next` → `status: "waiting"` | 대기 UI 표시, Firestore Stream 대기 |
| `/game/next` → 403 (선착순 정책 거부) | "다른 플레이어가 먼저 선택했습니다." 안내 |
| `/game/join` → 400 "정원이 가득 찼습니다." | 안내 후 메인으로 이동 |
| `/game/join` → 400 "이미 시작된 세션" | 안내 표시 |
| `/game/ready` → 400 "2명 미만" | 안내 유지, 대기 |

---

## 8. 세션 참여 진입점

현재 세션 ID를 공유하는 방식을 사용합니다. 진입 방법은 프론트가 결정합니다.

**권장 구현 옵션:**
- 세션 ID 직접 입력 (숫자/문자 코드)
- 딥링크 `app://game/join?session_id=xxx`
- QR 코드 생성

---

## 9. 싱글과의 차이 요약

| 항목 | 싱글 | 멀티 |
|---|---|---|
| `is_multi` | `false` | `true` |
| `/game/start` 응답 | `first_scene` 포함 | `lobby_status: "lobby"` |
| 로비 화면 | 없음 | 있음 |
| `/game/ready` | 사용 안 함 | 호스트가 호출 |
| `/game/next` 응답 | 항상 장면 | `status: "waiting"` 가능 |
| 실시간 동기화 | 본인만 | 전원 동일 Firestore 문서 구독 |

---

## 10. 체크리스트

- [ ] `POST /game/start` — `is_multi: true` 파라미터 추가
- [ ] 멀티 응답(`lobby_status: "lobby"`) 감지 후 로비 화면 진입
- [ ] 로비 화면 — 세션 ID 표시 및 공유 기능
- [ ] `POST /game/join` 연동
- [ ] Firestore `gameSessions/{session_id}` Stream 구독
- [ ] `players` 변화 감지 → 로비 참여자 목록 갱신
- [ ] `lobby_status` 변화 감지 → 게임 화면 자동 전환
- [ ] `POST /game/ready` — 호스트 전용 게임 시작 버튼
- [ ] `POST /game/next` `status: "waiting"` 응답 처리
- [ ] 충돌 해결 정책(host/majority/first)별 UI 분기
- [ ] `current_scene.status: "processing"` 로딩 스피너
- [ ] 선착순 정책 403 에러 처리
- [ ] 정원 초과 / 이미 시작된 세션 에러 처리

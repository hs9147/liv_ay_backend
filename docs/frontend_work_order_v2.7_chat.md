# 프론트엔드 작업지시서 — 멀티플레이 채팅 v2.7

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`
> 작성일: 2026-05-29

---

## 1. 개요

멀티플레이 룸 내 채팅은 두 가지 채널로 구성됩니다.

| 채널 | 범위 | 저장 위치 |
|---|---|---|
| **파티 채팅** | 같은 파티 멤버 간 | `multiInstances/{id}/messages` (type=party) |
| **1:1 DM** | 룸 내 임의 두 플레이어 | `multiInstances/{id}/messages` (type=dm) |

> **중요**: 채팅 메시지는 SSE room 스트림에 포함되지 않습니다.  
> Firestore sub-collection(`messages`)을 직접 리스닝하거나, API 폴링으로 수신합니다.

---

## 2. 메시지 데이터 구조

```ts
interface ChatMessage {
  message_id: string;        // UUID 12자
  sender_uid: string;
  sender_nickname: string;
  content: string;
  type: "party" | "dm";
  party_id: string | null;   // type=party일 때 채워짐
  target_uid: string | null; // type=dm일 때 채워짐
  sent_at: string;           // ISO datetime (UTC)
}
```

---

## 3. API

모든 요청에 `Authorization: Bearer {token}` 헤더 필요.  
Base path: `/api/v1/multi`

### 3-1. 파티 채팅

#### 메시지 전송

```
POST /api/v1/multi/{instance_id}/party/{party_id}/chat
Content-Type: application/json
```

```ts
// Request
{ "content": "안녕하세요!" }

// Response — 전송한 메시지 객체
ChatMessage
```

**권한 조건**: 요청자가 해당 `party_id`의 멤버여야 합니다.

#### 메시지 조회 (페이지네이션)

```
GET /api/v1/multi/{instance_id}/party/{party_id}/chat
  ?limit=50          // 기본값 50, 최대값 없음
  ?before_id={msg_id} // 커서 기반 이전 메시지 조회
```

```ts
// Response
{ "messages": ChatMessage[] }  // sent_at 오름차순
```

---

### 3-2. 1:1 DM

#### DM 전송

```
POST /api/v1/multi/{instance_id}/dm
Content-Type: application/json
```

```ts
// Request
{
  "target_uid": "uid_of_receiver",
  "content": "귓속말입니다."
}

// Response — 전송한 메시지 객체
ChatMessage
```

**권한 조건**: 요청자와 `target_uid` 모두 해당 룸의 `room_players`에 있어야 합니다.

#### DM 조회

```
GET /api/v1/multi/{instance_id}/dm/{target_uid}
  ?limit=50
```

```ts
// Response
{ "messages": ChatMessage[] }  // 양방향 메시지 합산, sent_at 오름차순
```

> `before_id` 페이지네이션은 DM 조회에서 지원하지 않습니다. limit으로만 제어합니다.

---

## 4. 실시간 수신 방식

### 방법 A — Firestore sub-collection 리스너 (권장)

`multiInstances/{instance_id}/messages` 컬렉션을 직접 구독합니다.

```ts
// 파티 채팅 리스너
const unsubParty = db
  .collection("multiInstances").doc(instanceId)
  .collection("messages")
  .where("type", "==", "party")
  .where("party_id", "==", myPartyId)
  .orderBy("sent_at", "asc")
  .limitToLast(100)
  .onSnapshot(snapshot => {
    snapshot.docChanges().forEach(change => {
      if (change.type === "added") {
        addMessageToUI(change.doc.data() as ChatMessage);
      }
    });
  });

// DM 리스너 (양방향 = 두 쿼리 합산)
const unsubDm1 = db.collection("multiInstances").doc(instanceId)
  .collection("messages")
  .where("type", "==", "dm")
  .where("sender_uid", "==", myUid)
  .where("target_uid", "==", targetUid)
  .orderBy("sent_at", "asc")
  .onSnapshot(...);

const unsubDm2 = db.collection("multiInstances").doc(instanceId)
  .collection("messages")
  .where("type", "==", "dm")
  .where("sender_uid", "==", targetUid)
  .where("target_uid", "==", myUid)
  .orderBy("sent_at", "asc")
  .onSnapshot(...);
```

> 룸 퇴장 시 `unsubParty()`, `unsubDm1()`, `unsubDm2()` 호출로 리스너를 반드시 해제합니다.

### 방법 B — API 폴링

Firestore SDK를 사용할 수 없는 환경에서는 `GET /party/{party_id}/chat`을 폴링합니다.  
폴링 주기: 3~5초. `before_id` 없이 호출하면 최신 50개를 반환합니다.

---

## 5. UI 구성 가이드

### 5-1. 채팅 패널 레이아웃

```
┌────────────────────────────────┐
│  [파티 채팅]   [DM ▼]          │  ← 탭 or 드롭다운
├────────────────────────────────┤
│  홍길동  14:32                  │
│  ← 안녕하세요!                  │  ← 타인 메시지 (왼쪽)
│                                │
│                  14:33  나      │
│          네, 반갑습니다! →      │  ← 내 메시지 (오른쪽)
│                                │
│  [더 이전 메시지 불러오기]       │  ← before_id 페이지네이션
├────────────────────────────────┤
│  [입력창_______________] [전송] │
└────────────────────────────────┘
```

### 5-2. DM 상대 선택

```
[DM ▼]
  ├─ 홍길동 (party_A)
  ├─ 이순신 (party_B)
  └─ ...
```

- `room_players` 목록(SSE로 수신)에서 나를 제외한 플레이어를 나열합니다.
- DM 패널은 선택한 상대의 메시지만 표시합니다.

### 5-3. 닉네임 표시

메시지 객체의 `sender_nickname`을 사용합니다. `room_players`에서 별도로 조회할 필요 없습니다.

---

## 6. 이전 메시지 불러오기 (파티 채팅)

```ts
// 초기 로드: 최신 50개
const { messages } = await api.get(`/multi/${instanceId}/party/${partyId}/chat`);
let oldestId = messages[0]?.message_id;

// 더 이전 불러오기
const { messages: older } = await api.get(
  `/multi/${instanceId}/party/${partyId}/chat?before_id=${oldestId}&limit=30`
);
oldestId = older[0]?.message_id;
// older를 messages 앞에 prepend
```

> `before_id`를 지정하면 해당 메시지 이전 항목을 `sent_at` 내림차순으로 반환 후 역정렬된 채로 응답합니다.  
> prepend 시 역정렬 불필요 — 서버가 sent_at 오름차순으로 반환합니다.

---

## 7. 에러 처리

| 상태코드 | 의미 | 처리 |
|---|---|---|
| 400 `Content is required` | 빈 메시지 전송 | 전송 버튼 비활성화로 예방 |
| 400 `target_uid and content are required` | DM 필드 누락 | 입력값 검증 후 전송 |
| 403 `Not in this party` | 타 파티 채팅 접근 | UI에서 자기 파티 채팅만 노출 |
| 403 `Not in this room` | 룸 미참가자 | 룸 이탈 처리 |
| 404 `Party not found` | 잘못된 party_id | 에러 토스트 표시 |

---

## 8. 구현 우선순위

1. **필수**
   - [ ] 파티 채팅 전송 / 조회 API 연결
   - [ ] Firestore 파티 채팅 리스너 (실시간 수신)
   - [ ] 기본 채팅 UI (말풍선, 닉네임, 시각)

2. **필수**
   - [ ] DM 전송 / 조회 API 연결
   - [ ] Firestore DM 리스너 (양방향 2쿼리 합산)
   - [ ] DM 상대 선택 UI

3. **선택**
   - [ ] 이전 메시지 페이지네이션 (`before_id`)
   - [ ] 미읽음 DM 뱃지 (로컬 상태로 관리)
   - [ ] 채팅 패널 접기/펼치기

---

## 9. 주의사항

- **채팅 메시지는 SSE room 스트림에 포함되지 않습니다.** 게임 상태(SSE)와 채팅(Firestore 리스너)을 별도 스트림으로 관리합니다.
- 룸 퇴장(`status: ended` 또는 사용자 이탈) 시 Firestore 리스너를 즉시 해제합니다.
- DM 리스너는 상대를 전환할 때마다 이전 리스너를 해제하고 새로 구독합니다.

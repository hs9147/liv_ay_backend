# 프론트엔드 작업지시서 — 콘텐츠 작성 멀티플레이 설정 v2.7

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`
> 작성일: 2026-05-29

---

## 1. 변경 요약

v2.7에서 콘텐츠(작품) 모델에 **멀티플레이 관련 필드 2개**가 추가되었습니다.

| 필드 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `individual_activity_allowed` | boolean | false | 파티/솔로별 독립 사건 진행 허용 |
| `temp_solo_allowed` | boolean | false | 파티 중 일시 솔로 전환 허용 |

기존 필드(`game_mode`, `max_players`, `party_size_limit` 등)는 변경 없습니다.  
이 문서는 기존 멀티플레이 설정 UI 전체를 포함해 **최신 스펙 기준**으로 작성합니다.

---

## 2. 멀티플레이 설정 필드 전체 목록

콘텐츠 생성(`POST /api/v1/content`) · 수정(`PATCH /api/v1/content/{id}`) · 임시저장(`POST /api/v1/content/draft`)에 모두 포함됩니다.

```ts
interface MultiplayerSettings {
  max_players: number;              // 1~10, 기본 1
  game_mode: "sync" | "async";     // 동기(턴제) | 비동기(실시간), 기본 "sync"
  turn_time_limit: number;          // 분 단위, 기본 0(제한없음)
  timeout_change: "none" | "minor" | "moderate" | "drastic";  // 제한시간 초과 패널티
  party_size_limit: number;         // 1~5, 기본 1 (1=개인플레이, 2~5=파티 허용)
  allow_late_join: boolean;         // 게임 시작 후 참가 허용, 기본 false
  allow_party_change: boolean;      // 게임 중 파티 변경 허용, 기본 false
  individual_activity_allowed: boolean;  // ★ v2.7 신규: 파티별 독립 사건 허용
  temp_solo_allowed: boolean;            // ★ v2.7 신규: 일시 솔로 전환 허용
  character_selection: "player" | "random";  // 캐릭터 배정 방식
  character_selection_public: boolean;        // 다른 플레이어의 캐릭터 공개 여부
  game_rules: string;               // 최대 300자, 플레이어에게 표시되는 게임 규칙
}
```

---

## 3. 필드 상세 및 UI 규칙

### 3-1. 플레이어 수 (`max_players`)

```
범위: 1~10
기본값: 1
```

- `max_players = 1` → 싱글 플레이 콘텐츠. 나머지 멀티 설정 숨김(또는 비활성화) 처리.
- `max_players ≥ 2` → 멀티플레이 설정 전체 표시.

---

### 3-2. 게임 모드 (`game_mode`)

| 값 | 표시 | 설명 |
|---|---|---|
| `"sync"` | 동기식 / 턴제 | 전원 입력 완료 후 AI가 일괄 처리 |
| `"async"` | 비동기식 / 실시간 | 제출 순서대로 즉시 처리 |

---

### 3-3. 제한 시간 (`turn_time_limit` + `timeout_change`)

```
turn_time_limit: 0~1440 (분), 0=제한없음
timeout_change:  "none" | "minor" | "moderate" | "drastic"
```

`turn_time_limit = 0`이면 `timeout_change`는 항상 `"none"` (비활성화).

```
┌──────────────────────────────────────┐
│  제한 시간  [  0  ] 분 (0=제한없음)   │
│  초과 패널티 [없음 ▼]                 │  ← turn_time_limit > 0일 때만 활성
│    없음 / 경미 / 일반 / 급격           │
└──────────────────────────────────────┘
```

---

### 3-4. 파티 크기 (`party_size_limit`)

```
범위: 1~5
1 = 개인 플레이 (파티 없음)
2~5 = 파티 허용 (해당 인원까지)
```

- `party_size_limit = 1`이면 `allow_party_change`, `individual_activity_allowed`, `temp_solo_allowed` 비활성화.

---

### 3-5. 개별활동 허용 (`individual_activity_allowed`) ★ v2.7 신규

```
조건: party_size_limit ≥ 2
기본값: false
```

`true`이면 파티/솔로마다 **독립된 사건**을 진행합니다.  
같은 사건이 파티마다 다른 맥락으로 진행되며, 각 파티의 세계 시간·장소가 달라질 수 있습니다.

```
┌─────────────────────────────────────────────────┐
│  ☐  개별 활동 허용                               │
│     파티별로 독립된 사건을 진행합니다.            │
│     (체크 시 일시 솔로 옵션 활성화)              │
└─────────────────────────────────────────────────┘
```

---

### 3-6. 일시 솔로 허용 (`temp_solo_allowed`) ★ v2.7 신규

```
조건: individual_activity_allowed = true
기본값: false
```

`true`이면 파티 중 멤버가 일시적으로 솔로로 전환해 독립 행동할 수 있습니다.

```
┌─────────────────────────────────────────────────┐
│  ☐  일시 솔로 전환 허용                          │
│     파티원이 일시적으로 솔로로 독립 행동 가능.    │
│     (개별 활동 허용 시에만 선택 가능)            │
└─────────────────────────────────────────────────┘
```

**UI 종속 관계:**

```
individual_activity_allowed = false → temp_solo_allowed 비활성화(회색 처리)
individual_activity_allowed = true  → temp_solo_allowed 선택 가능
```

---

### 3-7. 캐릭터 배정 (`character_selection`)

| 값 | 설명 |
|---|---|
| `"player"` | 플레이어가 직접 선택 |
| `"random"` | 서버가 랜덤 배정 |

`character_selection_public`: 다른 플레이어의 캐릭터 정보를 공개할지 여부.

---

### 3-8. 게임 규칙 (`game_rules`)

```
최대 300자 텍스트
게임 시작 전 플레이어에게 표시되는 커스텀 룰
```

---

## 4. API

### 콘텐츠 생성

```
POST /api/v1/content
Authorization: Bearer {token}
Content-Type: application/json
```

멀티플레이 설정 포함 예시:

```json
{
  "title": "...",
  "synopsis": "...",
  "context": "...",
  "characters": [...],
  "background": {...},
  "max_players": 4,
  "game_mode": "sync",
  "turn_time_limit": 10,
  "timeout_change": "minor",
  "party_size_limit": 2,
  "allow_late_join": false,
  "allow_party_change": true,
  "individual_activity_allowed": true,
  "temp_solo_allowed": true,
  "character_selection": "player",
  "character_selection_public": true,
  "game_rules": "모든 플레이어는 협력하여 사건을 해결합니다."
}
```

### 콘텐츠 수정 (부분 업데이트)

```
PATCH /api/v1/content/{content_id}
```

변경된 필드만 전송합니다. 예:

```json
{
  "individual_activity_allowed": true,
  "temp_solo_allowed": false
}
```

### 콘텐츠 조회 응답 (`ContentDetail`)

게임 시작 전 콘텐츠 상세 조회 시 멀티플레이 설정 전체가 반환됩니다:

```ts
interface ContentDetail {
  // ... 기본 필드 ...
  max_players: number;
  game_mode: string;
  turn_time_limit: number;
  timeout_change: string;
  party_size_limit: number;
  allow_late_join: boolean;
  allow_party_change: boolean;
  individual_activity_allowed: boolean;  // ★
  temp_solo_allowed: boolean;            // ★
  character_selection: string;
  character_selection_public: boolean;
  game_rules: string;
}
```

콘텐츠 **목록** 조회(`ContentSummary`)에는 `max_players`만 포함됩니다.

---

## 5. 설정 UI 전체 구성 예시

```
[ 멀티플레이 설정 ]

최대 참가자  [  4  ]명  (1~10)

게임 방식    ● 동기식(턴제)   ○ 비동기식(실시간)

파티 크기    [  2  ]명 (1=개인, 2~5=파티)

제한 시간    [ 10  ]분 (0=제한없음)
초과 패널티  [ 경미 ▼ ]                  ← 제한시간 > 0 시 활성

─────────────────────────────────────
☑  늦은 참가 허용
☑  파티 변경 허용
☑  개별 활동 허용          ← party_size_limit ≥ 2 시 활성
  └ ☑  일시 솔로 전환 허용  ← individual_activity_allowed=true 시 활성

캐릭터 배정  ● 플레이어 선택   ○ 랜덤
☑  캐릭터 정보 공개

게임 규칙 (선택, 최대 300자)
┌──────────────────────────────────┐
│                                  │
└──────────────────────────────────┘
```

---

## 6. 유효성 검사

| 조건 | 처리 |
|---|---|
| `max_players = 1` | 멀티플레이 설정 숨김 또는 비활성 |
| `party_size_limit = 1` | `allow_party_change`, `individual_activity_allowed`, `temp_solo_allowed` 비활성 |
| `turn_time_limit = 0` | `timeout_change`를 `"none"`으로 강제 |
| `individual_activity_allowed = false` | `temp_solo_allowed`를 `false`로 강제 |
| `game_rules` 길이 > 300 | 입력 막기 또는 제출 시 에러 표시 |

---

## 7. 구현 우선순위

1. **필수**
   - [ ] `individual_activity_allowed` 체크박스 추가 (콘텐츠 생성/수정 폼)
   - [ ] `temp_solo_allowed` 체크박스 추가 (개별활동 허용 시에만 활성)
   - [ ] `ContentDetail` 응답에서 두 필드 파싱 및 게임 시작 화면에 표시

2. **선택**
   - [ ] `individual_activity_allowed = true`일 때 플레이어에게 사전 안내 문구 표시
   - [ ] 콘텐츠 목록/카드에 멀티플레이 뱃지 (`max_players` 기반)

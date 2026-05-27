# v2.51 프론트엔드 작업지시서

**대상 브랜치:** `claude/backend-scene-event-v2.5-gBWaP`  
**기준:** v2.5 이전 작업지시 이후 추가 변경분

---

## 1. `world_state.events[eid].stage` — float 단일 필드로 변경

### 변경 전
```json
{
  "stage": 2,
  "stage_progress": 0.7
}
```

### 변경 후
```json
{
  "stage": 2.7
}
```

- `stage_progress` 필드 **삭제됨**
- `stage`는 `0.0 ~ 6.0` 범위의 float
- 정수 부분 = 단계 번호, 소수 부분 = 해당 단계 내 진행률
- 단계 이름 표시 필요 시: `STAGE_NAMES[Math.floor(stage)]`

```
STAGE_NAMES = ["미발생", "도입", "전개", "위기", "절정", "결론", "종료"]
// 인덱스 0~6
```

---

## 2. `current_time` / `current_site` — 계층 초기화 규칙

상위 필드 변경 시 하위 필드가 자동으로 빈 문자열(`""`)로 초기화되어 내려옴.

| 변경된 필드 | 초기화되는 하위 필드 |
|---|---|
| `year` | `date`, `day_of_week`, `time_period` |
| `date` | `day_of_week`, `time_period` |
| `region` | `place` |

빈 문자열(`""`)인 필드는 미설정으로 처리.

---

## 3. `completion_effects` 삭제

콘텐츠 데이터(`events[]`)에 `completion_effects` 필드가 더 이상 존재하지 않음.  
해당 필드를 참조하는 코드가 있다면 제거.

---

## 4. 사건 우선도(priority) 레이블 정정

| 값 | 레이블 |
|---|---|
| 0 | 긴급 |
| 1 | 메인 |
| 2 | 서브 |
| 3 | 일상 |

이전 레이블(`0=선택, 1=보통, 2=중요, 3=핵심`)은 폐기.  
UI에서 우선도를 표시하는 경우 위 레이블로 교체.

---

## 5. 활성 사건 단계 진행 방식 변경

`active_event_ids`에 복수의 사건이 있을 때, **priority 숫자가 가장 낮은 사건(긴급 우선) 하나만** 매턴 stage가 진행됨.

나머지 active 사건은 stage 유지 → 해당 사건 종료 시 자동으로 다음 주 사건이 됨.

`world_state` 값에 이미 반영되어 내려오므로 프론트 표시 로직 변경 불필요.

---

## 응답 구조 (변경 없음, 확인용)

```json
{
  "scene_id": "...",
  "situation": "...",
  "dialogue": "...",
  "choices": [...],
  "char_states": {
    "캐릭터명": {
      "emotion": { "희": 50, "노": 30, "애": 40, "락": 60 },
      "mental": { "평온": 70, "이성": 100, "의지": 80 },
      "physical": { "체력": 90, "피로": 70, "부상": 100 },
      "location": { "region": "서울", "place": "홍대" },
      "appearance": { "outfit": "교복", "hair": "단발" },
      "relationships": {
        "주인공": { "호의": 60, "악의": 0, "신뢰": 50, "두려움": 10 }
      }
    }
  },
  "coin_spent": 2,
  "coin_balance": 98,
  "turn_count": 5,
  "debug": {
    "world_state": {
      "current_time": {
        "year": "",
        "date": "3/15",
        "day_of_week": "금",
        "time_period": "저녁"
      },
      "current_site": {
        "region": "서울",
        "place": "홍대"
      },
      "events": {
        "evt_001": {
          "stage": 2.7,
          "stage_summaries": ["도입 요약", "전개 요약"],
          "similarity": 0.0
        }
      },
      "active_event_ids": ["evt_001"],
      "finished_event_ids": [],
      "possible_event_ids": ["evt_002"]
    }
  }
}
```

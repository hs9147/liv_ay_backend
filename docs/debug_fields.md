# next_scene debug 세부항목

## 현재 반환 구조

```json
{
  "debug": {
    "world_state": { ... },
    "state_changes": { ... },
    "stage_advances": [ ... ],
    "referenced_scene_id": "scene_001",
    "referenced_scene_position": 0.42
  }
}
```

---

## world_state

`apply_state_changes` 반영 후 최신 게임 세계 상태

```json
{
  "current_time": {
    "year": "string",
    "date": "string",
    "day_of_week": "string",
    "time_period": "string"
  },
  "current_site": {
    "region": "string",
    "place": "string"
  },
  "events": {
    "evt_001": {
      "stage": 2.3,
      "stage_summary": "string",
      "similarity": 0.75
    }
  },
  "active_event_ids": ["evt_001"],
  "finished_event_ids": ["evt_000"],
  "possible_event_ids": ["evt_002"]
}
```

---

## state_changes

AI가 반환한 원본 상태 변화 (반영 전 raw 값)

```json
{
  "char_states": {
    "character_id": {
      "emotion_delta":      { "희": 0, "노": 0, "애": 0, "락": 0 },
      "mental_delta":       { "평온": 0, "이성": 0, "의지": 0 },
      "physical_delta":     { "체력": 0, "피로": 0, "부상": 0 },
      "relationship_delta": { "다른캐릭터_id": { "호의": 0, "악의": 0, "신뢰": 0, "두려움": 0 } },
      "location":           { "region": "string", "place": "string" },
      "appearance":         { "outfit": "string", "hair": "string" },
      "goals":              "string",
      "plans":              "string",
      "reveal_secret":      "string",
      "reveal_name":        true
    }
  },
  "current_time": { "year": "", "date": "", "day_of_week": "", "time_period": "" },
  "current_site": { "region": "", "place": "" },
  "outcome_description": "string"
}
```

---

## stage_advances

이번 턴에 정수 경계를 넘은 사건 목록 (빈 배열이면 단계 변경 없음)

```json
[
  { "event_id": "evt_001", "prev_stage": 1, "curr_stage": 2 }
]
```

---

## referenced_scene_id / referenced_scene_position

이번 장면 생성 시 AI가 참고한 원작 씬의 `scene_id`와, situation이 해당 씬 원문에서 어느 위치(0.0~시작 ~ 1.0~끝)에 해당하는지를 나타내는 진행도.
참고한 씬이 없으면 둘 다 `null`.

---

## 추가 가능 항목

| 항목 | 내용 | 출처 |
|------|------|------|
| `char_states` | 반영 후 최신 캐릭터 상태 전체 | `layer2["char_states"]` |
| `turn_count` | 현재 턴 번호 | `layer2["turn_count"]` |
| `consecutive` | uid별 연속 선택 보정 현황 | `layer2["party_states"][uid]["consecutive"]` |
| `multiplier` | 이번 턴 적용된 강도 배수 | `estimated_change / 100.0 × change_modifier` |
| `choice_text` | AI에 전달된 실제 선택 텍스트 | `choice_text` |
| `is_custom` | 커스텀 입력 여부 | `is_custom` |
| `cache_hit` | scene 캐시 적중 여부 | `_generate_scene` 내부 |

# GET /content/me/{content_id} 응답 구조

작성자 전용 콘텐츠 상세 조회. `contents_public` + `contents_private` flat merge 반환.

---

## 최상위 필드

| 필드 | 타입 | 설명 |
|---|---|---|
| `content_id` | `string` | 콘텐츠 식별자 |
| `author_uid` | `string` | 작성자 UID |
| `title` | `string` | 제목 |
| `synopsis` | `string` | 시노프시스 |
| `status` | `"draft" \| "saved" \| "registered" \| "published"` | 상태 |
| `context` | `string` | context 원문 (GCS에서 다운로드) |
| `context_storage_url` | `string` | GCS URL (내부용) |
| `eval_score` | `number` | 흥행 평가 점수 (0~100) |
| `eval_detail` | `object \| null` | 항목별 점수 + 평가 이력 |
| `avg_rating` | `number` | 별점 평균 |
| `rating_count` | `number` | 별점 수 |
| `play_count` | `number` | 플레이 수 |
| `unique_user_count` | `number` | 고유 플레이어 수 |
| `is_published` | `boolean` | 공개 여부 |
| `is_registered` | `boolean` | 작품등록 여부 |
| `is_adult` | `boolean` | 성인 콘텐츠 여부 |
| `is_hidden` | `boolean` | 숨김 여부 |
| `is_featured` | `boolean` | 오늘의 기대작 여부 |
| `created_at` | `timestamp` | 최초 생성 시각 |
| `updated_at` | `timestamp` | 최종 수정 시각 |

---

## `characters[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `character_id` | `string` | 캐릭터 식별자 |
| `is_protagonist` | `boolean` | 주인공 여부 |
| `static` | `object` | 고정정보 (아래 참조) |
| `behavioral` | `object` | 행동정보 (아래 참조) |
| `initial_state` | `object` | 첫 등장 상태 (아래 참조) |
| `relationships` | `object` | 관계 상태 (게임 세션용, 초기값 `{}`) |

### `static`

| 필드 | 타입 | 설명 |
|---|---|---|
| `name` | `string` | 이름 |
| `titles` | `string[]` | 호칭/별칭 목록 |
| `gender` | `"male" \| "female" \| "unknown"` | 성별 |
| `age` | `number \| null` | 나이 |
| `age_group` | `"불명" \| "아동" \| "청소년" \| "청년" \| "성인" \| "중년" \| "고령"` | 연령대 |
| `voice_profile` | `{ tone, pitch, speed } \| null` | TTS 음성 프로필 |
| `personality` | `string` | 성격 |
| `job` | `string` | 직업/역할 |
| `appearance` | `string` | 전체 외형 |
| `face` | `string` | 얼굴 |
| `body_type` | `string` | 체형 |
| `skin_tone` | `string` | 피부톤 |
| `atmosphere` | `string` | 분위기 |
| `speech_style` | `string` | 말투 |
| `talent` | `string` | 재능/특기 |
| `secret` | `string` | 게임 중 드러날 수 있는 비밀 |
| `hidden` | `string` | AI만 인지하는 내부 정보 |
| `forbidden` | `string` | 절대 금지 행동/발언 |
| `race` | `string` | 종족 (항상 `"human"`) |
| `base_image_url` | `string \| null` | 기본 캐릭터 이미지 URL |
| `required_appearance` | `boolean` | 멀티플레이 등장 필수 여부 |
| `is_playable` | `boolean` | 멀티플레이 선택 가능 여부 |

### `behavioral`

| 필드 | 타입 | 설명 |
|---|---|---|
| `background` | `string` | 배경/이력 |
| `values` | `string` | 가치관 |
| `restrictions` | `string` | 제한/금기 |
| `desires` | `string` | 욕망 |
| `abilities` | `string` | 능력/스킬 |
| `trauma` | `string` | 트라우마 |

> `goals` / `plans` / `tasks` 는 게임 세션 시작 시 AI가 동적 생성하며 여기엔 포함되지 않습니다.

### `initial_state`

| 필드 | 타입 | 설명 |
|---|---|---|
| `outfit` | `string` | 첫 등장 의상 |
| `hair` | `string` | 첫 등장 헤어스타일 |
| `region` | `string` | 첫 등장 지역 |
| `place` | `string` | 첫 등장 장소 |

---

## `character_relationships[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `char_a` | `string` | 주체 `character_id` |
| `char_b` | `string` | 대상 `character_id` |
| `subject_name` | `string` | 주체 표시용 이름 |
| `target_name` | `string` | 대상 표시용 이름 |
| `affection` | `number` | 호의 (0~100) |
| `hostility` | `number` | 적대 (0~100) |
| `trust` | `number` | 신뢰 (0~100) |
| `fear` | `number` | 두려움 (0~100) |

> 관계는 방향이 있습니다. `(char_a → char_b)`와 `(char_b → char_a)`는 별도 항목입니다.

---

## `events[]`

| 필드 | 타입 | 설명 |
|---|---|---|
| `event_id` | `string` | 사건 식별자 |
| `name` | `string` | 사건명 |
| `description` | `string` | 사건 설명 |
| `priority` | `0 \| 1 \| 2 \| 3` | 긴급 / 메인 / 서브 / 일상 |
| `allow_repeat` | `boolean` | stage 6 완료 후 재발생 허용 여부 |
| `scene_ids` | `string[]` | 소속 씬 ID 목록 |
| `stage_range` | `string[]` | 사건의 서사 단계 범위 |
| `scene_stages` | `{ [scene_id]: string[] }` | 씬별 서사 단계 |
| `first_occurrence_condition` | `{ time, character_changes } \| null` | 1차 발생조건 |
| `character_actions` | `{ [이름]: { background, values, ... } }` | 캐릭터별 행동정보 |
| `triggers` | `object` | 발생조건 (아래 참조) |
| `world_state` | `object` | 사건 시작 시점 세계 상태 |
| `completion_effects` | `object` | 완료 효과 |

### `triggers`

| 필드 | 타입 | 설명 |
|---|---|---|
| `event_stages` | `[{ event_id, event_name, min_stage, max_stage }]` | 다른 사건 진행 단계 조건 |
| `event_results` | `[{ event_id, event_name, stage, result }]` | 다른 사건 완료 결과 조건 |
| `character_states` | `[{ character_name, stat, min_value, max_value }]` | 캐릭터 상태 조건 |
| `character_relations` | `[{ char_a, char_b, relation, min_value, max_value }]` | 캐릭터 관계 조건 |
| `character_locations` | `[{ character_name, location_keyword }]` | 캐릭터 위치 조건 |
| `required_characters` | `string[]` | 발생 필수 캐릭터 |
| `forbidden_characters` | `string[]` | 발생 불가 캐릭터 |
| `current_time` | `string` | 발생 시간대 키워드 |

---

## `background`

| 필드 | 타입 | 설명 |
|---|---|---|
| `era` | `string` | 시대 |
| `time_of_day` | `string` | 시간대 |
| `special` | `string` | 특수 설정 |
| `description` | `string` | 세계관 설명 |
| `image_url` | `string \| null` | 배경 이미지 URL |

---

## 멀티플레이 설정

| 필드 | 타입 | 설명 |
|---|---|---|
| `max_players` | `number` | 최대 플레이어 수 |
| `game_mode` | `"sync" \| "async"` | 턴제 / 실시간 |
| `conflict_resolution` | `"host" \| "majority" \| "first"` | 충돌 해결 방식 |
| `turn_time_limit` | `number` | 턴 제한 시간 (초, 0=제한 없음) |
| `timeout_change` | `"none" \| "minor" \| "moderate" \| "drastic"` | 시간 초과 시 상태 변화 |
| `game_rules` | `string` | 게임 규칙 텍스트 |
| `allow_late_join` | `boolean` | 도중 참여 허용 |
| `party_size_limit` | `number` | 파티 크기 제한 |
| `allow_party_change` | `boolean` | 파티 변경 허용 |
| `character_selection` | `"player" \| "random"` | 캐릭터 선택 방식 |
| `character_selection_public` | `boolean` | 캐릭터 선택 공개 여부 |

---

## `eval_detail`

흥행 평가 실행 후 채워집니다. 평가 전에는 `null`.

| 필드 | 타입 | 설명 |
|---|---|---|
| `originality` | `number` | 독창성 (0~25) |
| `immersion` | `number` | 몰입도 (0~25) |
| `character_appeal` | `number` | 캐릭터 매력 (0~25) |
| `interactivity` | `number` | 상호작용성 (0~25) |
| `total` | `number` | 합계 (0~100) |
| `reason` | `string` | 평가 이유 |
| `evaluated_at` | `timestamp` | 평가 시각 |
| `next_eval_allowed_at` | `timestamp` | 재평가 가능 시각 |

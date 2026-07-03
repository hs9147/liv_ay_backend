# 프론트 전달 사항 — 캐릭터 참조 데이터 정규화 (initial_relations / triggers)

콘텐츠 저장 로직에서 캐릭터 참조 방식을 정리했습니다. 프론트에 직접 영향이 있는 항목만 정리합니다.

## 1. `initial_relations.char_a` / `char_b` — 응답 형식이 이름 → `character_id`로 변경

- **요청(작성/수정 시 전송) 형식은 변경 없음**: `ContentCreateRequest`/`ContentUpdateRequest`/draft 요청의 `initial_relations[].char_a/char_b`는 지금처럼 **캐릭터 이름**으로 보내면 됩니다. 서버가 저장 시점에 `character_id`로 변환합니다.
- **응답(조회 시 수신) 형식이 변경됨**: 콘텐츠 상세 조회(`get_content_detail` 등) 응답의 `initial_relations[].char_a/char_b`에는 이제 캐릭터 이름이 아니라 **`character_id`** (예: `char_a1b2c3d4`)가 담겨 내려옵니다.
  - 화면에 표시할 때는 같은 응답에 포함된 `characters[].character_id` ↔ `characters[].static.name`을 이용해 id → 이름으로 변환해서 표시해야 합니다.
- **기존(레거시) 콘텐츠 주의**: 이번 변경 이전에 수동 생성 경로로 만들어져 이후 한 번도 수정/저장되지 않은 콘텐츠는 `initial_relations.char_a/char_b`에 여전히 **이름**이 저장되어 있을 수 있습니다. 즉 콘텐츠에 따라 `char_a/char_b` 값이 이름일 수도, id일 수도 있는 과도기 데이터가 존재합니다.
  - 표시 로직에서 `characters` 목록과 매칭할 때, 값이 `character_id`와 일치하지 않으면 이름으로 간주해 폴백 매칭하는 방식으로 양쪽을 모두 처리하는 것을 권장합니다.

## 2. 사건 트리거 `character_states[].character_name` / `character_relations[].char_a/char_b` — 호칭이 정규화된 실명으로 통일

- AI 추출(자동 저장) 경로로 새로 생성/저장되는 콘텐츠부터, 사건 트리거 조건에 들어가는 캐릭터 참조는 "오빠"/"선생님" 같은 호칭(alias) 대신 **정규화된 실명**(`static.name`과 동일한 값)으로 저장됩니다.
- 콘텐츠 편집/미리보기 화면에서 트리거 조건의 캐릭터 이름을 그대로 표시하거나 캐릭터 목록과 문자열 비교를 하고 있다면, 새로 추출된 콘텐츠에서는 항상 실명 기준으로 일관되게 매칭됩니다.
- 단, 이 정규화는 **추출 경로에서 새로 저장될 때만** 적용되며, 기존에 이미 저장된 콘텐츠의 트리거 데이터를 소급 변경하지는 않습니다. 따라서 과거에 추출된 콘텐츠에는 여전히 호칭이 남아있을 수 있습니다.

## 3. `required_characters` / `forbidden_characters` — 이름 대신 `character_id`로 저장

- **요청(작성/수정 시 전송) 형식은 변경 없음**: 편집 화면의 캐릭터 선택 칩은 그대로 **캐릭터 이름** 목록으로 보내면 됩니다. 서버가 저장 시점에(추출 자동 저장·수동 저장·에피소드 생성·캐릭터 병합 모두 포함) `character_id`로 변환합니다.
- **응답(조회 시 수신) 형식이 변경됨**: 콘텐츠 상세 조회 응답의 `events[].triggers.required_characters`/`forbidden_characters`에는 이제 캐릭터 이름이 아니라 **`character_id`**가 담겨 내려옵니다.
  - 화면에 표시하거나 선택 칩 초기 상태를 계산할 때는 `initial_relations`와 동일하게 `characters[].character_id` ↔ `characters[].static.name`으로 id → 이름 변환이 필요합니다.
- 기존 데이터가 없어 레거시(이름 기반) 데이터 호환 처리는 하지 않습니다.

## 3. 영향 없는 부분

- 게임플레이 중 표시되는 호칭/대사 텍스트(예: "오빠", "선생님" 같은 상황별 호칭)는 `static.titles`/`speech_style`/관계 상태의 `호칭` 기반의 별도 로직(`context_builder`)에서 처리되며, 이번 변경과 무관하게 그대로 동작합니다.

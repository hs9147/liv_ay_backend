# 프론트엔드 작업지시: 캐릭터 병합 (작품 작성)

> **작성일:** 2026-06-08  
> **대상 레포:** `hs9147/liv_ay_frontend`  
> **관련 백엔드 브랜치:** `claude/character-id-name-info-1RSk9`

---

## 개요

작품 편집 화면에서 두 캐릭터를 하나로 합칠 수 있는 병합 기능을 구현한다.  
추출 단계에서 같은 인물이 다른 이름으로 중복 생성되거나, 임시 캐릭터를 정식 등장인물에 통합하는 시나리오에서 사용한다.

- **제거 대상 (A):** 병합 후 삭제되는 캐릭터
- **유지 대상 (B):** 병합 후 남는 캐릭터

---

## 엔드포인트

```
POST /content/{content_id}/characters/merge
Authorization: Bearer {token}
Content-Type: application/json
```

### 요청 바디

```json
{
  "char_a_id": "char_001",
  "char_b_id": "char_002"
}
```

| 필드 | 타입 | 설명 |
|------|------|------|
| `char_a_id` | string | 제거할 캐릭터 ID (A) |
| `char_b_id` | string | 유지할 캐릭터 ID (B) |

### 성공 응답 `200 OK`

```json
{
  "merged": true,
  "char_a_id": "char_001",
  "char_b_id": "char_002"
}
```

### 오류 응답

| 상태 코드 | 원인 |
|-----------|------|
| `400 Bad Request` | A와 B가 같은 ID / 캐릭터를 찾을 수 없음 |
| `403 Forbidden` | 해당 작품의 작가가 아님 |

---

## 병합 동작 상세

병합은 **B 우선** 원칙으로 동작한다. B에 이미 값이 있으면 A 값을 덮어쓰지 않고, B에 없는 정보만 A에서 가져온다.

### 1. 호칭 (titles)

A의 이름과 A의 호칭 목록이 B의 호칭 목록에 추가된다.  
중복 및 B의 현재 이름(`name_b`)과 같은 값은 제외.

```
B.titles 결과 = B.titles ∪ [A.name] ∪ A.titles  (name_b 제외, 중복 제외)
```

### 2. 고정 정보 (static)

B에 값이 없는(비어있는) 필드만 A 값으로 채운다.

| 필드 | 우선 규칙 |
|------|-----------|
| `gender`, `age`, `age_group` | B가 `null/""/unknown/불명`이면 A 값 사용 |
| `base_image_url`, `voice_profile` | B가 없으면 A 값 사용 |
| `race`, `personality`, `job`, `appearance`, `face`, `body_type`, `skin_tone`, `atmosphere`, `speech_style`, `talent`, `secret`, `hidden`, `forbidden` | B가 빈 문자열/null이면 A 값 사용 |

### 3. 행동 정보 (behavioral)

B에 값이 없는 필드만 A 값으로 채운다.  
대상 필드: `background`, `goals`, `plans`, `tasks`, `values`, `restrictions`, `desires`, `abilities`, `trauma`

### 4. 관계 (relationships)

- A의 관계 중 B에 없는 대상만 B의 관계에 추가 (B 기존값 유지)
- 다른 캐릭터들의 관계에서 A 참조 → B 참조로 교체
- A–B 자기참조 제거

### 5. 이벤트 참조 (이름 기반)

이벤트 내 A의 이름(`A.name`) 참조를 B의 이름(`B.name`)으로 교체.  
교체 대상 필드:

| 이벤트 필드 | 설명 |
|-------------|------|
| `onstage_characters[]` | 무대 위 인물 목록 |
| `triggers.required_characters[]` | 필수 등장 조건 |
| `triggers.forbidden_characters[]` | 금지 등장 조건 |
| `triggers.character_states[].character_name` | 캐릭터 상태 조건 |
| `triggers.character_relations[].char_a / .char_b` | 관계 조건 대상 |
| `triggers.character_locations[].character_name` | 위치 조건 |
| `character_behavioral` (키 이름) | 이벤트별 행동 정보 키 |
| `first_occurrence_condition.character_changes` (키 이름) | 발동 조건 변화 대상 |

### 6. 초기 관계 (initial_relations)

`initial_relations` 배열에서 `char_a_id` → `char_b_id`로 교체.  
자기참조(A–A, B–B) 및 중복 쌍 제거.

### 7. A 캐릭터 제거

위 모든 처리 완료 후 A 캐릭터가 `characters` 목록에서 삭제된다.

---

## UI 구현 요구사항

### 진입점

작품 편집 화면의 캐릭터 목록에서 병합 기능을 노출한다.  
권장 패턴: 캐릭터 카드 컨텍스트 메뉴(⋮) 또는 편집 모드의 "이 캐릭터로 병합" 액션.

### 플로우

```
1. 사용자가 A 캐릭터의 "병합" 액션 선택
       ↓
2. B 선택 화면: 현재 캐릭터 목록에서 A를 제외한 캐릭터 선택
       ↓
3. 확인 다이얼로그 표시 (아래 내용 포함)
       ↓
4. 확인 → API 호출
       ↓
5. 성공 → 캐릭터 목록 새로고침 (A 제거, B 유지 확인)
   실패 → 오류 메시지 표시
```

### 확인 다이얼로그 필수 문구

```
"[A 이름]을(를) [B 이름]에 병합합니다.

- [A 이름]의 호칭, 비어있는 정보, 관계가 [B 이름]으로 이전됩니다.
- 이벤트에서 [A 이름] 참조가 [B 이름]으로 변경됩니다.
- [A 이름] 캐릭터는 삭제됩니다.

이 작업은 되돌릴 수 없습니다."

[취소]  [병합]
```

### 로딩 / 상태 처리

| 상태 | 처리 |
|------|------|
| API 호출 중 | 병합 버튼 비활성화 + 로딩 인디케이터 |
| `200 OK` | 다이얼로그 닫기 → 캐릭터 목록 갱신 → "병합 완료" 스낵바 |
| `400` | "캐릭터 정보를 찾을 수 없습니다." 오류 메시지 |
| `403` | "내 작품만 수정할 수 있습니다." 오류 메시지 |
| 네트워크 오류 | "오류가 발생했습니다. 다시 시도해주세요." |

### 제약 사항

- A와 B가 동일한 캐릭터이면 병합 버튼 비활성화 (클라이언트에서 사전 차단)
- 캐릭터가 1명뿐인 작품에서는 병합 메뉴 자체를 숨김
- 작품 상태(`status`)가 `draft` / `saved` / `registered` / `published` 모두 병합 가능  
  (백엔드는 작가 권한만 검증하고 상태 제한 없음)

---

## 캐릭터 목록 갱신 방법

병합 성공 후 `GET /content/me/{content_id}` 재호출로 최신 캐릭터 목록을 가져온다.  
로컬 상태에서 `char_a_id`만 제거하는 낙관적 업데이트는 **사용하지 말 것** — 이벤트 참조 변경까지 포함된 전체 데이터를 서버에서 받아야 한다.

---

## 구현 체크리스트

- [ ] 캐릭터 카드에 병합 진입 액션 추가
- [ ] B 캐릭터 선택 화면 구현 (A 제외 목록)
- [ ] 확인 다이얼로그 구현 (위 문구 포함)
- [ ] `POST /content/{content_id}/characters/merge` API 연동
- [ ] 로딩/성공/실패 상태 처리
- [ ] 성공 후 `GET /content/me/{content_id}` 재호출로 캐릭터 목록 갱신
- [ ] 캐릭터 1명일 때 병합 메뉴 숨김 처리
- [ ] A == B 동일 캐릭터 클라이언트 사전 차단

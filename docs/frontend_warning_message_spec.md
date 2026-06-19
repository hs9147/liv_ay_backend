# 프론트엔드 변경 사항: `warning_message` 필드

## 개요

콘텐츠 안전 필터(AI 응답 거부 또는 15세 이하 부적절 콘텐츠 차단) 작동 시 백엔드가 `warning_message` 필드를 반환합니다.
해당 필드는 선택적(optional)이며, 안전 필터가 작동한 경우에만 존재합니다.

---

## 엔드포인트별 `warning_message` 위치

| 엔드포인트 | 위치 | 비고 |
|---|---|---|
| `POST /game/next` | 응답 최상위 | `coin_spent = 0` (환불 완료) |
| `POST /game/start` | `first_scene` 내부 | 첫 장면 생성 시 |
| `POST /game/ready` | `first_scene` 내부 | 멀티 시작 (구 경로) |
| `POST /game/hint` | 응답 최상위 | `coin_spent = 0` (환불 완료) |
| `GET /multi/.../stream` (SSE) | 파티의 `display_scene` 내부 | 실시간 스트림 |
| `POST /multi/.../next` | 응답 최상위 | `coin_spent = 0` (환불 완료) |

---

## 응답 예시

### 싱글플레이 next_scene (safety 발동)

```json
{
  "situation": "잠시 정적이 흐른다.",
  "dialogue": [],
  "choices": [
    {"id": 1, "text": "주위를 둘러본다", "choice_type": "conservative"},
    {"id": 2, "text": "말을 건다", "choice_type": "progressive"},
    {"id": 3, "text": "이동한다", "choice_type": "move"}
  ],
  "warning_message": "⚠️ 이전 선택으로 인해 부적절한 내용이 생성될 수 있어 장면이 조정되었습니다. 다른 선택지를 선택해 주세요.",
  "coin_spent": 0,
  "coin_balance": 47,
  "turn_count": 5
}
```

### 힌트 (safety 발동)

```json
{
  "hint": "이 선택은 예상치 못한 결과로 이어질 수 있습니다.",
  "coin_spent": 0,
  "coin_balance": 48,
  "warning_message": "⚠️ 이전 선택으로 인해 부적절한 내용이 생성될 수 있어 장면이 조정되었습니다. 다른 선택지를 선택해 주세요."
}
```

### 정상 응답 (safety 미발동)

`warning_message` 필드 자체가 없음.

---

## 프론트 구현 사항

### 1. 경고 UI 표시

- `warning_message` 존재 시 토스트 또는 배너로 메시지 표시
- 메시지 텍스트는 서버에서 제공 (하드코딩 불필요)

### 2. 코인 잔액 갱신

- safety 발동 시 `coin_spent = 0` 반환 (서버에서 환불 처리 완료)
- 응답의 `coin_balance` 값으로 UI 갱신

### 3. 장면 표시

- safety fallback 장면은 정상 장면과 동일한 구조
- `situation`, `dialogue`, `choices` 모두 유효한 값 포함
- 기존 렌더링 로직 그대로 사용 가능

### 4. 판단 로직

```dart
// 예시 (Dart/Flutter)
final warningMessage = response['warning_message'];
if (warningMessage != null) {
  showWarningBanner(warningMessage);
}
```

---

## 체크리스트

- [ ] `/game/next` 응답에서 `warning_message` 처리
- [ ] `/game/start` 응답의 `first_scene.warning_message` 처리
- [ ] `/game/hint` 응답에서 `warning_message` 처리
- [ ] SSE 스트림의 `display_scene.warning_message` 처리
- [ ] `/multi/.../next` 응답에서 `warning_message` 처리
- [ ] 경고 표시 시 코인 잔액 UI 정상 갱신 확인

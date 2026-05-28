# 프론트엔드 작업지시서 — 미디어 관리 v2.61

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`  
> 작성일: 2026-05-28

---

## 1. 개요

이미지 생성·관리 기능을 세 가지 UI 컨텍스트로 분리한다.

| 컨텍스트 | 진입 경로 | 기능 |
|---|---|---|
| **표지 이미지 변경** | 콘텐츠 편집 > 표지 | 해당 콘텐츠의 표지 이미지 생성 및 이전 목록에서 선택 |
| **캐릭터 이미지 변경** | 콘텐츠 편집 > 캐릭터 카드 | 해당 캐릭터의 이미지 생성 및 이전 목록에서 선택 |
| **미디어 보관함** | 프로필 > 보관함 | 내가 생성한 모든 미디어 탭별 조회 및 삭제 |

---

## 2. API 엔드포인트 목록

### 2-1. 이미지 생성

| 엔드포인트 | 보석 | 설명 |
|---|---|---|
| `POST /api/v1/content/{content_id}/generate-cover` | 1💎 | 콘텐츠 표지 이미지 생성 |
| `POST /api/v1/image/generate/character` | 1💎 | 캐릭터 이미지 생성 |
| `POST /api/v1/game/generate/image` | 2💎 | 장면 이미지 생성 (게임플레이) |
| `POST /api/v1/game/generate/video` | 10💎 | 장면 동영상 생성 (게임플레이) |

### 2-2. 미디어 조회

| 엔드포인트 | 설명 |
|---|---|
| `GET /api/v1/media/library?type=` | 전체 보관함 (탭 필터) |
| `GET /api/v1/media/content/{content_id}/cover` | 콘텐츠 표지 이미지 목록 |
| `GET /api/v1/media/content/{content_id}/character/{character_id}` | 캐릭터 이미지 목록 |
| `POST /api/v1/media/{media_id}/apply` | 이전 이미지 콘텐츠에 적용 |

### 2-3. 기타

| 엔드포인트 | 설명 |
|---|---|
| `GET /api/v1/image/styles` | 화풍 목록 조회 |
| `DELETE /api/v1/media/{media_id}` | 미디어 삭제 |

---

## 3. 표지 이미지 변경

### 3-1. 생성 요청

```
POST /api/v1/content/{content_id}/generate-cover
Authorization: Bearer {token}
Content-Type: application/json
```

```ts
interface CoverGenRequest {
  character_ids: string[];  // 빈 배열이면 배경/분위기 위주 프롬프트
  style: 'anime' | 'watercolor' | 'sketch' | 'realistic';  // 기본: 'anime'
}
```

**응답:**
```ts
interface CoverGenResponse {
  thumbnail_url: string;  // 생성된 이미지 URL (콘텐츠에 즉시 적용됨)
  gem_spent: number;      // 1
  gem_balance: number;
}
```

### 3-2. 이전 이미지 목록 조회

```
GET /api/v1/media/content/{content_id}/cover
Authorization: Bearer {token}
```

**응답:** `MediaLibraryResponse` (→ 섹션 6 참고)

### 3-3. UI 흐름

```
콘텐츠 편집 화면 > [표지 이미지 변경] 버튼
  └─ 표지 이미지 팝업
       ├─ [새로 생성] 탭
       │    ├─ 화풍 선택 (anime / watercolor / sketch / realistic)
       │    ├─ 캐릭터 선택 (선택 시 캐릭터 외형 반영)
       │    └─ [1💎 생성] 버튼
       │         → 로딩 중 → 생성 완료 → 표지에 즉시 반영
       │
       └─ [이전 이미지] 탭
            ├─ 해당 콘텐츠의 표지 이미지 목록 표시
            ├─ expires_at=null → "사용 중" 뱃지 (현재 표지)
            ├─ expires_at=날짜 → "N시간 후 삭제" 뱃지
            └─ 이미지 클릭 → [이 이미지로 변경]
                             POST /api/v1/media/{media_id}/apply
```

> **주의:** 새 이미지 생성 시 기존 "사용 중" 표지는 자동으로 24시간 만료 처리된다.

---

## 4. 캐릭터 이미지 변경

### 4-1. 생성 요청

```
POST /api/v1/image/generate/character
Authorization: Bearer {token}
Content-Type: application/json
```

```ts
interface CharacterImageGenRequest {
  content_id: string;
  target: 'character';          // 고정값
  character_id: string;         // 필수
  style: 'anime' | 'watercolor' | 'sketch' | 'realistic';
  prompt_override?: string;     // max 500자, 없으면 캐릭터 정보로 자동 생성
}
```

**응답:**
```ts
interface CharacterImageGenResponse {
  image_url: string;    // 생성된 이미지 URL (캐릭터에 즉시 적용됨)
  gem_spent: number;    // 1
  gem_balance: number;
  style: string;
  is_cached: boolean;
}
```

### 4-2. 이전 이미지 목록 조회

```
GET /api/v1/media/content/{content_id}/character/{character_id}
Authorization: Bearer {token}
```

**응답:** `MediaLibraryResponse` (→ 섹션 6 참고)

### 4-3. UI 흐름

```
캐릭터 카드 > [이미지 변경] 버튼
  └─ 캐릭터 이미지 팝업
       ├─ [새로 생성] 탭
       │    ├─ 화풍 선택
       │    ├─ 직접 프롬프트 입력 (선택, 미입력 시 자동 생성)
       │    └─ [1💎 생성] 버튼
       │         → 로딩 중 → 생성 완료 → 캐릭터 이미지에 즉시 반영
       │
       └─ [이전 이미지] 탭
            ├─ 해당 캐릭터의 이미지 목록 표시
            ├─ expires_at=null → "사용 중" 뱃지
            ├─ expires_at=날짜 → "N시간 후 삭제" 뱃지
            └─ 이미지 클릭 → [이 이미지로 변경]
                             POST /api/v1/media/{media_id}/apply
```

---

## 5. 미디어 보관함

### 5-1. 조회 요청

```
GET /api/v1/media/library?type={type}
Authorization: Bearer {token}
```

| `type` 파라미터 | 포함 항목 |
|---|---|
| 없음 (기본) | 전체 |
| `cover` | 표지 이미지 |
| `character` | 캐릭터 이미지 |
| `image` | 장면 이미지 |
| `video` | 장면 동영상 |

### 5-2. 탭 UI 구성

```
┌─────────────────────────────────────────────────┐
│ 미디어 보관함                                      │
│ [전체] [표지] [캐릭터] [장면이미지] [장면동영상]      │
├─────────────────────────────────────────────────┤
│  ┌────┐ ┌────┐ ┌────┐ ┌────┐                   │
│  │이미지│ │이미지│ │이미지│ │이미지│  ...             │
│  │[사용중]│ │12h후│ │23h후│ │     │               │
│  └────┘ └────┘ └────┘ └────┘                   │
└─────────────────────────────────────────────────┘
```

- 최신순 정렬
- `expires_at=null` → "사용 중" 뱃지 (초록)
- `expires_at=날짜` → "N시간 후 삭제" 뱃지 (주황 → 빨강)
- 이미지 길게 누름 → [삭제] 옵션

### 5-3. 삭제 요청

```
DELETE /api/v1/media/{media_id}
Authorization: Bearer {token}
```

**응답:** `{"message": "삭제 완료."}`

---

## 6. 이전 이미지 적용 (`apply`)

```
POST /api/v1/media/{media_id}/apply
Authorization: Bearer {token}
```

body 없음. `media_id`만으로 타입(cover/character)과 대상을 자동 판별한다.

**응답:**
```ts
interface ApplyMediaResponse {
  media_id: string;
  type: 'cover' | 'character';
  url: string;   // 적용된 이미지 URL
}
```

**동작:**
- `type=cover` → 콘텐츠 `thumbnail_url` 갱신
- `type=character` → 해당 캐릭터 `base_image_url` 갱신
- 기존 "사용 중(`expires_at=null`)" 이미지는 24시간 후 만료로 자동 전환
- 적용된 이미지의 `expires_at`은 `null`로 설정

| 에러 | 상태코드 |
|---|---|
| 미디어 없음 | 404 |
| 권한 없음 | 403 |
| 잘못된 타입 (image/video) | 400 |

---

## 7. 공통 응답 형식 (`MediaLibraryResponse`)


```ts
interface MediaItem {
  id: string;
  type: 'cover' | 'character' | 'image' | 'video';
  url: string;
  content_id: string | null;
  character_id: string | null;  // type=character일 때만 존재
  scene_id: string | null;      // type=image|video일 때만 존재
  context_path: string | null;
  created_at: string;           // ISO datetime 문자열
  expires_at: string | null;    // null = 사용 중 (만료 없음), 날짜 문자열 = 만료 예정
}

interface MediaLibraryResponse {
  items: MediaItem[];
}
```

### `expires_at` 표시 가이드

```ts
function getExpiryLabel(expiresAt: string | null): string {
  if (expiresAt === null) return '사용 중';
  const remaining = new Date(expiresAt).getTime() - Date.now();
  const hours = Math.floor(remaining / 3_600_000);
  if (hours <= 0) return '곧 삭제';
  return `${hours}시간 후 삭제`;
}
```

---

## 7. 화풍 목록 조회

```
GET /api/v1/image/styles
```

**응답:**
```ts
interface StyleInfo {
  id: 'anime' | 'watercolor' | 'sketch' | 'realistic';
  label: string;   // "애니메이션", "수채화", "스케치", "실사"
  model: string;
  preview_url: string | null;
}

interface StylesResponse {
  styles: StyleInfo[];
}
```

화풍 선택 UI는 이 목록을 동적으로 렌더링한다.

---

## 8. 에러 처리

| HTTP 상태 | 의미 | 처리 |
|---|---|---|
| 402 | 보석 부족 | "보석이 부족합니다." → 보석 충전 화면 유도 |
| 400 | 생성 실패 (AI 오류) | "이미지 생성에 실패했습니다. 보석이 환불됩니다." |
| 404 | 미디어 없음 | "삭제된 미디어입니다." |
| 403 | 권한 없음 | 무시 또는 목록 새로고침 |

> 생성 실패 시 백엔드가 **자동 환불**하므로, 클라이언트는 별도 환불 처리 불필요.

---

## 9. 구현 우선순위

1. **필수**
   - [ ] 화풍 목록 API 연동 (`GET /image/styles`)
   - [ ] 표지 이미지 생성 UI + 즉시 반영
   - [ ] 캐릭터 이미지 생성 UI + 즉시 반영
   - [ ] 미디어 보관함 탭 UI (전체/표지/캐릭터/장면이미지/장면동영상)
   - [ ] `expires_at` 기반 뱃지 표시

2. **필수 (이전 이미지 재사용)**
   - [ ] 표지 변경 팝업 > "이전 이미지" 탭 — `GET /media/content/{id}/cover`
   - [ ] 캐릭터 변경 팝업 > "이전 이미지" 탭 — `GET /media/content/{id}/character/{id}`
   - [ ] 이전 이미지 선택 → 적용 (apply 엔드포인트 백엔드 추가 예정)

3. **선택**
   - [ ] 장면 이미지/동영상 생성 버튼 (게임플레이 화면)
   - [ ] 보관함 이미지 길게 누름 삭제

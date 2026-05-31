# 프론트엔드 작업지시서 — 미디어 생성 기능

> 백엔드 PR #66 기준. 인증 헤더: `Authorization: Bearer <Firebase ID Token>`

---

## 1. 공통 개념

### 보석(Gem) 비용

| 기능 | 비용 | 환불 |
|---|---|---|
| 캐릭터 이미지 생성 | 1 보석 | 실패 시 자동 환불 |
| 표지 이미지 생성 | 1 보석 | 실패 시 자동 환불 |
| 장면 이미지 생성 | 2 보석 | 실패 시 자동 환불 |
| 장면 비디오 생성 | 10 보석 | 실패 시 자동 환불 |

응답의 `gem_balance` 필드로 차감 후 잔액을 즉시 반영할 것.

### 화풍(Style)

```
GET /image/styles
```

```jsonc
// Response
{
  "styles": [
    { "id": "anime",          "label": "애니",     "model": "cagliostrolab/animagine-xl-3.1" },
    { "id": "webtoon",        "label": "웹툰",     "model": "stabilityai/stable-diffusion-xl-base-1.0" },
    { "id": "semi_realistic", "label": "세미리얼", "model": "runwayml/stable-diffusion-v1-5" },
    { "id": "realistic",      "label": "리얼",     "model": "SG161222/Realistic_Vision_V5.1_noVAE" }
  ]
}
```

- 화풍 선택 UI는 이 목록을 동적으로 렌더링할 것 (하드코딩 금지)
- 기본값: `anime`

---

## 2. 캐릭터 이미지 생성

### 엔드포인트

```
POST /image/generate/character
```

### Request

```jsonc
{
  "content_id": "string",       // 필수
  "target": "character",        // 고정
  "character_id": "string",     // 필수 (target=character 시)
  "style": "anime",             // ImageStyle enum
  "prompt_override": "string"   // 선택 — 직접 프롬프트 입력 시
}
```

### Response

```jsonc
{
  "image_url": "https://firebasestorage.googleapis.com/...",  // WebP
  "gem_spent": 1,
  "gem_balance": 42,
  "style": "anime",
  "is_cached": false
}
```

### 동작

- AI가 캐릭터 static 정보(외모, 헤어, 의상 등)로 SD 프롬프트 자동 생성
- 생성 성공 시 해당 캐릭터의 `base_image_url`이 자동 갱신됨 (이후 표지/장면 이미지에 반영)
- 이미지 크기: 832×1216 (세로형 WebP)

---

## 3. 표지 이미지 생성

### 엔드포인트

```
POST /content/{content_id}/cover/generate
```

### Request

```jsonc
{
  "character_ids": ["char_a", "char_b"],  // 선택 — 최대 3명
  "style": "anime",
  "prompt_override": "string"             // 선택
}
```

### Response

```jsonc
{
  "thumbnail_url": "https://firebasestorage.googleapis.com/...",
  "gem_spent": 1,
  "gem_balance": 41
}
```

### 동작

- `character_ids` 있으면 해당 캐릭터의 `base_image_url`로 img2img(IP-Adapter) 적용
- 없으면 제목·시놉시스 기반 txt2img
- 생성 즉시 `contents_public.thumbnail_url` 갱신됨

---

## 4. 장면 이미지 생성

### 엔드포인트

```
POST /game/generate/image
```

### Request

```jsonc
{
  "session_id": "string",  // 필수
  "scene_id": "string",    // 필수
  "style": "anime"
}
```

### Response

```jsonc
{
  "image_url": "https://firebasestorage.googleapis.com/...",
  "gem_spent": 2,
  "gem_balance": 39,
  "style": "anime",
  "media_id": "abc123"
}
```

### 동작

- 현재 장면(situation, location)과 등장 캐릭터 외형으로 AI가 SD 프롬프트 생성
- 캐릭터 `base_image_url` 있으면 img2img 적용 (없으면 txt2img)
- 생성된 URL이 `gameSessions/{session_id}/current_scene/background_image_url`에 저장됨
- 장면 화면의 배경으로 표시할 것

---

## 5. 장면 비디오 생성 ← **신규**

### 엔드포인트

```
POST /game/generate/video
```

### Request

```jsonc
{
  "session_id": "string",  // 필수
  "scene_id": "string",    // 필수
  "style": "anime"
}
```

### Response

```jsonc
{
  "video_url": "https://firebasestorage.googleapis.com/...",  // MP4
  "thumbnail_url": "https://firebasestorage.googleapis.com/...",  // 키프레임 이미지 (WebP)
  "gem_spent": 10,
  "gem_balance": 29,
  "style": "anime",
  "media_id": "def456"
}
```

### 내부 처리 흐름 (프론트엔드 참고용)

```
요청
 │
 ├─ AI: 이미지 프롬프트 + 모션 프롬프트 동시 생성
 ├─ 키프레임 이미지 생성 → GCS 저장
 ├─ gameSessions.current_scene.background_image_url = keyframe_url  ← 장면 배경 갱신
 ├─ 키프레임 + 모션 프롬프트 → img2vid (provider에 따라 30~300초 소요)
 └─ 완료: video_url + thumbnail_url 반환
```

### 주요 포인트

- **장면 이미지를 먼저 생성할 필요 없음** — 비디오 생성 중에 키프레임이 자동 생성되어 배경으로 저장됨
- `thumbnail_url` = 키프레임 이미지 URL → 비디오 재생 전 썸네일로 사용
- `video_url` = 실제 MP4 → `<video>` 태그로 재생
- 소요 시간이 길어 **로딩 UX 필수** (30초~5분 예상). 완료 전까지 버튼 비활성화 권장
- 실패 시 10보석 자동 환불됨 (서버 처리, 별도 요청 불필요)

### 에러 코드

| HTTP | 상황 |
|---|---|
| 400 | 잘못된 요청 (scene_id, session_id 오류) |
| 402 | 보석 부족 |

---

## 6. 미디어 보관함

### 목록 조회

```
GET /media/library?type={cover|character|image|video}
```

```jsonc
{
  "items": [
    {
      "id": "abc123",
      "type": "video",
      "url": "https://...",           // MP4 또는 WebP
      "scene_id": "scene_01",
      "content_id": "content_xyz",
      "character_id": "",
      "context_path": "media/context/...",
      "created_at": "2026-05-31T...",
      "expires_at": "2026-06-01T..."  // null이면 영구 보관 (in_use)
    }
  ]
}
```

**주의**: 비디오 아이템에는 `thumbnail_url`이 Firestore에 저장되어 있으나 현재 `/media/library` 응답에는 미포함. 썸네일이 필요하면 백엔드에 필드 추가 요청 필요.

### 이전 이미지 적용 (표지/캐릭터만)

```
POST /media/{media_id}/apply
```

```jsonc
// Response
{
  "media_id": "abc123",
  "type": "cover",   // 또는 "character"
  "url": "https://..."
}
```

- `cover` → `contents_public.thumbnail_url` 갱신
- `character` → 해당 캐릭터 `base_image_url` 갱신

### 미디어 삭제

```
DELETE /media/{media_id}
```

---

## 7. UI 구현 가이드

### 장면 화면 레이아웃

```
┌──────────────────────────────┐
│  배경 이미지 (background_image_url 또는 keyframe_url)
│  ┌──────────────────────────┐ │
│  │  장면 텍스트 / 선택지     │ │
│  └──────────────────────────┘ │
│                                │
│  [장면 이미지 생성 2💎]  [비디오 생성 10💎]
└──────────────────────────────┘
```

### 비디오 생성 버튼 상태 관리

```
idle     → "장면 비디오 생성 10💎"
loading  → "생성 중... (최대 5분)" + 스피너 + 버튼 비활성화
success  → 비디오 플레이어 표시 (thumbnail_url → src poster)
error    → "생성 실패. 보석이 환불되었습니다." + 재시도 버튼
```

### 보석 잔액 표시

- 모든 생성 응답의 `gem_balance`로 헤더/사이드바 잔액 즉시 갱신
- 402 에러 수신 시 "보석이 부족합니다" 안내 + 충전 유도

### 화풍 선택 UI

- 장면 이미지/비디오 생성 버튼 인근에 화풍 드롭다운 또는 탭 배치
- 선택한 화풍은 세션 내 유지 (localStorage 저장 권장)
- `GET /image/styles` 응답으로 동적 렌더링

---

## 8. Firestore 실시간 구독 필드

게임 세션 진행 중 아래 필드를 실시간 구독하면 서버 업데이트를 즉시 반영 가능:

```
gameSessions/{session_id}
  └─ current_scene
       └─ background_image_url   ← 장면 이미지/비디오 생성 시 갱신
```

비디오 생성 완료 후 `background_image_url`이 키프레임 URL로 갱신되므로, Firestore 리스너로 배경을 자동 교체할 수 있음.

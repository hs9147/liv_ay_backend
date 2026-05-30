# 프론트엔드 작업지시서 — 이미지 스타일 명칭 변경 v2.7

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`
> 작성일: 2026-05-30

---

## 1. 변경 내용

| 구분 | 이전 API 값 | 이전 표시명 | 새 API 값 | 새 표시명 |
|---|---|---|---|---|
| 유지 | `anime` | 애니메이션 | `anime` | **애니** |
| 변경 | `watercolor` | 수채화 | **`webtoon`** | **웹툰** |
| 변경 | `sketch` | 스케치 | **`semi_realistic`** | **세미리얼** |
| 유지 | `realistic` | 실사 | `realistic` | **리얼** |

---

## 2. 영향 받는 API

스타일 값(`style` 파라미터)을 받는 모든 엔드포인트:

```
POST /api/v1/content/generate-cover
POST /api/v1/content/{id}/characters/{cid}/generate-image
POST /api/v1/game/generate/image
POST /api/v1/game/generate/video
```

---

## 3. 스타일 목록 API

```
GET /api/v1/content/image-styles
```

```ts
interface StyleInfo {
  id: "anime" | "webtoon" | "semi_realistic" | "realistic";
  label: "애니" | "웹툰" | "세미리얼" | "리얼";
  model: string;
  preview_url: string | null;
}
```

---

## 4. 프론트 수정 사항

### 4-1. 하드코딩된 스타일 값 교체

```ts
// 기존
type ImageStyle = "anime" | "watercolor" | "sketch" | "realistic";

// 변경 후
type ImageStyle = "anime" | "webtoon" | "semi_realistic" | "realistic";
```

### 4-2. 표시명 매핑 교체

```ts
// 기존
const STYLE_LABEL: Record<string, string> = {
  anime: "애니메이션",
  watercolor: "수채화",
  sketch: "스케치",
  realistic: "실사",
};

// 변경 후
const STYLE_LABEL: Record<string, string> = {
  anime: "애니",
  webtoon: "웹툰",
  semi_realistic: "세미리얼",
  realistic: "리얼",
};
```

### 4-3. 저장된 사용자 설정 마이그레이션

로컬 스토리지/DB에 이전 스타일 값이 저장된 경우:

```ts
const STYLE_MIGRATION: Record<string, string> = {
  watercolor: "webtoon",
  sketch: "semi_realistic",
  // anime, realistic 유지
};

function migrateStyle(old: string): string {
  return STYLE_MIGRATION[old] ?? old;
}
```

---

## 5. 기본값

스타일 미지정 시 서버 기본값: **`anime`** (변경 없음)

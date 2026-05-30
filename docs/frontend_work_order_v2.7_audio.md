# 프론트엔드 작업지시서 — 오디오(BGM / SFX) v2.7

> 브랜치: `claude/backend-scene-event-v2.5-gBWaP`
> 작성일: 2026-05-30

---

## 1. 개요

게임 플레이 중 매 턴 응답에 BGM 힌트와 SFX 힌트가 포함됩니다.  
프론트는 이 힌트를 읽어 오디오를 재생·교체·정지합니다.

---

## 2. 턴 응답 오디오 필드

```ts
interface GameTurnResponse {
  // ... 기존 필드 ...
  bgm_hint:  BgmHint | null;
  sfx_hints: SfxHint[];
  tts_configs: TtsConfig[];
}

interface BgmHint {
  track_type: "event" | "character" | "theme";
  url: string;   // 재생 URL (GCS public URL 또는 CDN)
  action: "play" | "stop";
}

interface SfxHint {
  hint: "success" | "tension" | "select" | "click";
  url?: string;  // 커스텀 오버라이드 URL. 없으면 기본 에셋 사용
}
```

---

## 3. BGM 재생 규칙

### 3-1. 우선순위

```
1순위  event BGM   — 현재 진행 중인 사건에 설정된 트랙
2순위  character BGM — 씬에 등장한 캐릭터의 감정 트랙
3순위  theme BGM   — 콘텐츠 전체 기본 트랙
없음   null        — 현재 트랙 유지 (정지 아님)
```

### 3-2. 감정 → 트랙 키 매핑

| mood (AI 반환) | 트랙 키 |
|---|---|
| happy, joy, excited | 희 |
| angry, rage, hostile | 노 |
| sad, sorrow, grief | 애 |
| neutral, calm, content | 락 |

### 3-3. 동작 방식

```
bgm_hint == null        → 현재 재생 중인 BGM 유지
bgm_hint.action == "play" → 현재 트랙과 url이 다르면 크로스페이드로 교체
bgm_hint.action == "stop" → BGM 정지
```

루프 재생을 기본으로 합니다.

---

## 4. SFX 재생 규칙

### 4-1. 힌트별 의미

| hint | 발생 조건 | 기본 에셋 |
|---|---|---|
| `success` | 사건 완료 (stage == 6) | 성공음 |
| `tension` | 사건 중반 진입 (stage >= 3) | 긴장감 스팅 |
| `select` | 선택지 버튼 클릭 | 선택음 |
| `click` | 직접 입력(custom_text) 전송 | 클릭음 |

### 4-2. 커스텀 오버라이드

```ts
for (const sfx of sfx_hints) {
  const url = sfx.url ?? DEFAULT_SFX[sfx.hint];
  playSfx(url);
}
```

`sfx.url`이 있으면 유저가 상점에서 구매한 커스텀 효과음입니다.  
없으면 앱 번들의 기본 에셋(`DEFAULT_SFX`)을 사용합니다.

### 4-3. 여러 개 동시 재생

`sfx_hints`는 배열이므로 같은 턴에 `tension + success`가 함께 올 수 있습니다.  
순서대로 재생하거나 동시 재생합니다 (UX 판단).

---

## 5. 오디오 카탈로그 API

### 카탈로그 조회

```
GET /api/v1/audio/catalog?category=bgm|sfx|all
Authorization: Bearer {token}
```

```ts
interface AudioCatalogItem {
  item_id: string;
  catalog_item_id: string;
  name: string;
  category: "bgm" | "sfx";
  url: string;           // 미리듣기 URL
  owned: boolean;        // 유저 보유 여부
  shop_item_id?: string; // 미보유 시 구매 팝업용
}
```

---

## 6. 콘텐츠 오디오 설정 (제작자용)

콘텐츠 저장 API에 `audio_settings` 포함:

```ts
interface AudioSettings {
  theme_bgm?: AudioTrack;
  event_bgm?: Record<string, AudioTrack>;    // { "evt_001": track }
  character_bgm?: Record<string, Record<string, AudioTrack>>;  // { "char_id": { "희": track } }
  sfx_overrides?: Record<string, AudioTrack>; // { "success": track, "tension": track }
}

interface AudioTrack {
  url: string;
  catalog_item_id?: string;
}
```

### 설정 저장 엔드포인트

```
POST /api/v1/content          (신규 생성)
PUT  /api/v1/content/{id}     (수정)
```

body에 `audio_settings` 포함.

---

## 7. 상점 — 오디오 아이템 카테고리

| category | 내용 |
|---|---|
| `bgm_set` | BGM 트랙 묶음 (theme/event용) |
| `sfx_set` | SFX 효과음 세트 (`sfx_overrides` 적용) |
| `character_bgm_set` | 캐릭터 감정별 BGM 묶음 |

구매 후 `audio_catalog`의 `owned: true`로 반영되고,  
제작자 설정 UI에서 해당 트랙을 선택할 수 있게 됩니다.

---

## 8. 구현 우선순위

1. **필수**
   - [ ] 턴 응답에서 `bgm_hint` 읽어 BGM 크로스페이드 재생
   - [ ] `sfx_hints` 순서대로 SFX 재생 (기본 에셋 사용)

2. **필수**
   - [ ] `sfx.url` 있으면 커스텀 오버라이드 URL로 재생

3. **선택**
   - [ ] `GET /audio/catalog` 연동하여 콘텐츠 제작 화면에서 트랙 선택 UI
   - [ ] 미리듣기 버튼 (catalog item url 재생)
   - [ ] 미보유 트랙 클릭 시 `shop_item_id`로 구매 팝업 연결

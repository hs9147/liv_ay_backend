# Liv-ay 백엔드 핸드오버 문서 — v1.7 ~ v1.91

> **브랜치:** `claude/add-media-generation-IWldn`
> **작성일:** 2026-05-18
> **커버 범위:** v1.7 표지 이미지 생성 → 요구사항 갭 수정 → v1.8 BGM·SFX·TTS → v1.9 커스텀 상점 → v1.91 오디오 모델 정리

---

## v1.7 — 표지 이미지 생성 (1💎)

### 변경 파일

| 파일 | 내용 |
|---|---|
| `app/models/transaction.py` | `COVER_GEN`, `COVER_GEN_REFUND` 트랜잭션 타입 추가 |
| `app/services/image_gen_service.py` | `generate_cover()` 메서드 추가 |
| `app/routes/content.py` | `POST /content/{content_id}/generate-cover` 엔드포인트 추가 |

### API

```
POST /api/v1/content/{content_id}/generate-cover
Request:  { "character_ids": ["char_id_1"], "style": "anime" }
Response: { "thumbnail_url": "...", "gem_spent": 1, "gem_balance": N }
```

- `character_ids` 있음 → 캐릭터 외형 설명 기반 프롬프트 생성
- `character_ids` 없음 → 시놉시스 + 배경 설정 기반 분위기 이미지 생성
- 생성 결과: `covers/{content_id}/{style}.webp` (Firebase Storage, 만료 없음)
- `contents_public.thumbnail_url`, `contents_private.thumbnail_url` 동기 갱신
- 실패 시 자동 보석 환불

---

## 요구사항 갭 수정 (v1.1~v1.6 누락 항목)

### 변경 파일

| 파일 | 수정 내용 |
|---|---|
| `app/models/settlement.py` | 캐시 상품 2종 → 3종 번들로 교체 |
| `app/models/content.py` | `EventPriority`, `EventStage` IntEnum 추가 |
| `app/services/game_service.py` | 힌트 비용 1코인 확정, AI 사건 동조율 평가 추가 |
| `app/services/story_manager.py` | `calculate_match_rate()` 공식 변경 |
| `app/services/user_service.py` | `get_user_public()` 응답에 `first_content_posted` 추가 |

### 캐시 상품 3종 번들 (`app/models/settlement.py`)

```python
CASH_PURCHASE_PRODUCTS = {
    CashPurchaseType.GEM_SMALL:  {"cash_cost": 500,  "gem": 11,   "coin": 0},
    CashPurchaseType.GEM_LARGE:  {"cash_cost": 5000, "gem": 120,  "coin": 0},
    CashPurchaseType.COIN_SMALL: {"cash_cost": 500,  "gem": 0,    "coin": 1200},
}
```

이전: 50캐시=1💎, 10캐시=10🪙 (단위형 2종) → v1.7: 번들 3종

### 사건 Enum (`app/models/content.py`)

```python
class EventPriority(IntEnum):
    긴급 = 0   # 스토리 핵심 사건
    메인 = 1   # 주요 사건
    서브 = 2   # 보조 사건
    일상 = 3   # 배경/일상 사건

class EventStage(IntEnum):
    미발생 = 0
    도입 = 1
    전개 = 2
    위기 = 3
    절정 = 4
    결론 = 5
    종료 = 6
```

`Event.priority` 필드 타입이 `int` → `EventPriority`로 변경됨. 기존 정수값과 하위 호환.

### 힌트 비용

`HINT_COIN_COST = 1` — 1코인으로 확정 (중간에 2코인으로 잠시 변경됐다가 다시 1코인으로 확정)

### 세계관 동조율 AI 평가

사건 stage=6(종료) 도달 시 `_generate_event_similarity()` 자동 호출:

```python
async def _generate_event_similarity(
    self, event_name: str, event_description: str, stage_summaries: list[str]
) -> float:
    # AI에게 원작 사건 설명 vs 실제 진행 요약 비교 → 0-100 점수 반환
```

`calculate_match_rate()` 공식:
```python
match_rate = sum(ev_state.get("similarity", 0.0) for ev in all_events) / len(all_events)
```

이전: 핵심사건 70% + 캐릭터 30% 공식 → v1.7: 전체 사건 similarity 평균

### `first_content_posted` 응답 추가

`GET /auth/me` 응답에 `first_content_posted: bool` 포함. 미게시 계정 홈 배너 표시용.

---

## v1.8 — BGM·SFX·TTS 오디오 시스템

### 신규/변경 파일

| 파일 | 내용 |
|---|---|
| `app/models/content.py` | `VoiceProfile`, `AudioTrack`, `AudioSettings`, `CharacterStatic.voice_profile`, `ContentPrivate.audio_settings` |
| `app/models/game.py` | `BgmHint`, `GameScene.bgm_hint / sfx_hints / tts_configs` |
| `app/services/game_service.py` | `_compute_bgm_hint()`, `_compute_sfx_hints()`, `_compute_tts_configs()` |
| `app/routes/audio.py` | `GET /audio/catalog` 신규 |
| `app/main.py` | `audio_router` 등록 |

### 오디오 모델 (`app/models/content.py`)

```python
class VoiceProfile(BaseModel):
    tone:      VoiceTone = VoiceTone.활발   # 8종 (아래 v1.91 참조)
    age_group: AgeGroup  = AgeGroup.성인    # 4종
    pitch:     float     = 0.0              # -3 ~ +3
    speed:     float     = 1.0             # 0.85 ~ 1.15

class AudioTrack(BaseModel):
    url:             str
    catalog_item_id: Optional[str] = None  # 상점 아이템 연결용

class AudioSettings(BaseModel):
    theme_bgm:     Optional[AudioTrack] = None
    event_bgm:     dict[str, AudioTrack] = {}  # event_id → track
    character_bgm: dict[str, dict[str, AudioTrack]] = {}  # char_id → 희|노|애|락 → track
    sfx_overrides: dict[str, AudioTrack] = {}  # sfx_event → override
```

`AudioSettings`는 `ContentPrivate.audio_settings`에 저장됨.

### BGM 우선순위 로직

```
1. 활성 사건(active_event_ids) → event_bgm[event_id]
2. 장면 위 캐릭터 감정(희/노/애/락) → character_bgm[char_id][emotion_key]
3. 메인 테마 → theme_bgm
```

영문 mood → 한국어 키 정규화 (`_mood_map`):

```python
_mood_map = {
    "happy": "희", "joy": "희", "excited": "희",
    "angry": "노", "rage": "노", "hostile": "노",
    "sad": "애", "sorrow": "애", "grief": "애",
    "neutral": "락", "calm": "락", "content": "락",
}
```

### SFX 힌트 결정 로직

| 조건 | SFX 힌트 |
|---|---|
| `unlocked_characters`에 새 캐릭터 있음 | `"appear"` |
| 활성 사건 stage ≥ 3 (위기/절정) | `"tension"` |
| state_changes에 stage=6 도달 | `"success"` or `"fail"` |
| 일반 선택지 처리 | `"select"` |

### TTS 스텁

`scene` 응답에 `tts_configs` 포함 (스키마 설계 완료, TTS API 연동 미구현):

```json
"tts_configs": [
  {
    "character_id": "char_001",
    "text": "대사 텍스트",
    "voice_profile": { "tone": "활발", "age_group": "성인", "pitch": 0.0, "speed": 1.0 },
    "emotion": "neutral"
  }
]
```

### 게임 씬 응답 변경 (`app/models/game.py`)

```python
class BgmHint(BaseModel):
    track_type: str         # event | character | theme
    url: str
    action: str = "play"    # play | stop

class GameScene(BaseModel):
    # 기존 필드 ...
    bgm_hint:    Optional[BgmHint] = None
    sfx_hints:   list[str] = []
    tts_configs: list[dict] = []
```

### 오디오 카탈로그 API

```
GET /api/v1/audio/catalog?category=bgm|sfx|all
Response: {
  "items": [
    {
      "item_id": "bgm_001",
      "name": "로맨스 BGM",
      "url": "https://storage.googleapis.com/...",
      "category": "bgm",
      "owned": true,          # 사용자 소유 여부
      "shop_item_id": "shop_bgm_set_01"  # 구매 팝업용 역매핑
    }
  ]
}
```

Firestore 컬렉션: `audio_catalog` (플랫폼 기본 트랙)
사용자 소유: `users/{uid}/owned_catalog_items/{catalog_item_id}`

---

## v1.9 — 커스텀 아이템 상점

### 신규/변경 파일

| 파일 | 내용 |
|---|---|
| `app/models/shop.py` | `ShopItemCategory`, `ShopItem`, `ShopPurchaseRequest` |
| `app/models/transaction.py` | `ITEM_PURCHASE` 트랜잭션 타입 추가 |
| `app/routes/shop.py` | `GET /shop/items`, `POST /shop/purchase` 신규 |
| `app/main.py` | `shop_router` 등록 |

### 상점 아이템 모델 (`app/models/shop.py`)

```python
class ShopItemCategory(str, Enum):
    UI_SET            = "ui_set"
    SFX_SET           = "sfx_set"
    BGM_SET           = "bgm_set"
    CHARACTER_BGM_SET = "character_bgm_set"
    VOICE_CONCEPT     = "voice_concept"

class ShopItem(BaseModel):
    item_id:       str
    name:          str
    description:   str
    category:      ShopItemCategory
    gem_cost:      int
    preview_url:   Optional[str] = None
    catalog_items: list[str] = []   # audio_catalog item_id 목록
    is_available:  bool = True
```

Firestore 컬렉션: `shop_items`

### 상점 API

```
GET  /api/v1/shop/items?category=bgm_set|sfx_set|ui_set|character_bgm_set|voice_concept|all
Response: { "items": [ { ...ShopItem, "owned": bool } ] }

POST /api/v1/shop/purchase
Request:  { "item_id": "shop_bgm_set_01" }
Response: { "item_id": "...", "gem_spent": N, "gem_balance": N, "message": "..." }
```

구매 로직:
1. 보석 잔액 확인 → `CreditEngine.apply_gem(amount=-gem_cost)`
2. `users/{uid}/owned_items/{item_id}` Firestore 기록
3. `item.catalog_items`의 각 ID를 `users/{uid}/owned_catalog_items/{id}` 기록
4. `TransactionType.ITEM_PURCHASE` 트랜잭션 기록

---

## v1.91 — 오디오 모델 정리 + AI 오디오 추천

### 변경 파일

| 파일 | 내용 |
|---|---|
| `app/models/content.py` | `VoiceTone` 3종 → 8종, `AgeGroup` 추가, `EmotionVoice` 제거, `situation_bgm` 제거 |
| `app/services/game_service.py` | BGM 우선순위 5단계 → 3단계, `_mood_map` 추가 |
| `app/services/content_structure_extract_service.py` | AI 추출 시 오디오 추천 반환, 8종 톤·연령대 추론 프롬프트 |
| `app/routes/audio.py` | 카탈로그 응답에 `shop_item_id` 역매핑 추가 |
| `app/routes/content.py` | `extract-structure` 라우트에서 상점 아이템 조회 후 추천에 전달 |
| `app/models/content.py` | `ContentStructureExtractResponse`에 `audio_recommendations` 필드 추가 |

### VoiceTone 8종 (이전: 3종 영문)

```python
class VoiceTone(str, Enum):
    활발 = "활발"
    냉정 = "냉정"
    다정 = "다정"
    병약 = "병약"
    차분 = "차분"
    거침 = "거침"
    고상 = "고상"
    신비 = "신비"

class AgeGroup(str, Enum):
    소년 = "소년"
    청년 = "청년"
    성인 = "성인"
    노인 = "노인"
```

### 제거된 필드

- `EmotionVoice` 모델 삭제 (감정별 pitch_offset/speed)
- `VoiceProfile.emotion_variants` 삭제 → 감정별 음성 변주는 TTS API가 직접 처리
- `AudioSettings.situation_bgm` 삭제 (오프닝/전개/위기/엔딩 슬롯)
- `AudioSettings.place_bgm` 삭제 (장소별 BGM 슬롯)
- BGM 우선순위: 5단계(사건>감정>장소>상황>테마) → 3단계(사건>감정>테마)

### AI 추출 오디오 추천 (`ContentStructureExtractResponse`)

```python
class AudioRecommendation(BaseModel):
    theme_bgm_item_id:  Optional[str] = None   # BGM 세트 shop item_id
    sfx_set_item_id:    Optional[str] = None
    ui_set_item_id:     Optional[str] = None
    character_voices:   dict[str, dict[str, str]] = {}  # {name: {tone, age_group}}
    mood_keywords:      list[str] = []

class ContentStructureExtractResponse(BaseModel):
    characters: ...
    character_relationships: ...
    events: ...
    warnings: ...
    audio_recommendations: AudioRecommendation  # 신규
```

추천 로직:
1. AI가 `character_voice_tones`, `character_voice_age_groups`, `mood_keywords` 추출
2. `mood_keywords`로 상점 아이템 이름/설명 키워드 매칭 → BGM/SFX/UI 세트 자동 추천
3. 상점에 아이템 없거나 매칭 실패 → `null` 반환 (오류 아님)

---

## Firestore 컬렉션 요약

| 컬렉션 | 용도 |
|---|---|
| `audio_catalog` | 플랫폼 기본 BGM/SFX 카탈로그 |
| `shop_items` | 판매 중인 상점 아이템 |
| `users/{uid}/owned_items/{item_id}` | 구매한 상점 아이템 |
| `users/{uid}/owned_catalog_items/{catalog_item_id}` | 구매로 획득한 오디오 카탈로그 트랙 |

---

## 환경변수 변경 없음

v1.7~v1.91에서 신규 환경변수 없음. 기존 `VERTEX_AI_*`, `GCP_PROJECT_ID` 그대로 사용.

---

## 검증 체크리스트

- [ ] `POST /content/{id}/generate-cover` → `contents_public.thumbnail_url` 갱신 확인
- [ ] `GET /auth/me` → `first_content_posted` 필드 포함 확인
- [ ] 힌트 요청 → **1코인** 차감 확인
- [ ] 캐시 상품 상점 → 3종 표시 (500캐시=11💎, 5000캐시=120💎, 500캐시=1200🪙)
- [ ] 사건 stage=6 도달 → `world_state.events[id].similarity` 0-100 값
- [ ] `GET /audio/catalog` → `owned`, `shop_item_id` 필드 포함 확인
- [ ] `GET /shop/items?category=bgm_set` → 상점 아이템 반환
- [ ] `POST /shop/purchase` → 보석 차감 + `owned_items` + `owned_catalog_items` 기록
- [ ] `POST /game/next` 응답 → `bgm_hint.track_type` (event/character/theme 중 하나)
- [ ] `bgm_hint` 캐릭터 감정 BGM: 영문 mood(`happy`, `angry` 등) → 희/노/애/락 자동 변환
- [ ] `POST /content/extract-structure` 응답 → `audio_recommendations.character_voices` 각 캐릭터별 `{tone, age_group}` 포함

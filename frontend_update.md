# 백엔드 추출 API 변경사항 공유 (다국어 지원 강화)

안녕하세요, 프론트엔드 팀.
이번 백엔드 업데이트로 AI 상세 추출 시 다국어(한국어, 영어, 일본어, 중국어) 지원이 강화되었습니다. 프론트엔드에 미치는 영향과 활용 방법을 정리하여 공유해 드립니다.

## 주요 변경사항
기존에는 `title`(제목)과 `synopsis`(설명)에 대해서만 4개 국어 번역이 이루어졌으나, 이제 **`genre`(장르), `era`(시대 배경), 그리고 각 `character name`(캐릭터 이름)** 에 대해서도 4개 국어 추출 및 저장이 지원됩니다.

### 1. API 요청(Request) 변경
콘텐츠 추출을 요청하는 기존 API에 `genre` 필드가 추가되었습니다.
- **POST `/api/v1/content/extract-structure`** (무료/동기 추출)
- **POST `/api/v1/content/extract-structure-async`** (유료/비동기 추출)
- **POST `/api/v1/content/stream/generate-episode-stream`** (에피소드 스트리밍)

위 API들의 Request Body (`ContentStructureExtractRequest`, `EpisodeGenerateRequest`)에 `genre` (문자열)를 포함해서 넘겨주시면, AI가 이를 반영하여 다국어 번역을 수행합니다.

### 2. API 응답(Response) 유지
- **응답 페이로드 변경 없음:** 이번 다국어 데이터(`genre_i18n`, `era_i18n` 등)는 API 응답(Response JSON)을 통해 직접 프론트엔드로 전달되지 않습니다.
- 비동기 진행 상태 체크(`/extraction/progress`) 응답 구조도 기존과 동일하게 유지됩니다.

### 3. Firestore 데이터 구조 변경
추출된 다국어 데이터는 모두 Firestore에 안전하게 저장되며, 프론트엔드는 기존처럼 Firestore 문서를 구독(Subscribe)하거나 조회하여 이 데이터들을 사용할 수 있습니다.

#### 3-1. `contents_public` 컬렉션 문서 (콘텐츠 메타데이터)
Firestore의 `contents_public/{content_id}` 문서에 다음 필드들이 추가/업데이트 되었습니다.
```json
{
  "title_i18n": {"ko": "...", "en": "...", "ja": "...", "zh": "..."},
  "synopsis_i18n": {"ko": "...", "en": "...", "ja": "...", "zh": "..."},
  "genre_i18n": {"ko": "...", "en": "...", "ja": "...", "zh": "..."}, // 신규
  "era_i18n": {"ko": "...", "en": "...", "ja": "...", "zh": "..."}     // 신규
}
```

#### 3-2. `contents_private` 컬렉션 내 캐릭터 정보
Firestore의 `contents_private/{content_id}` 문서 내 `characters` 배열에 있는 각 캐릭터의 `static` 객체에 이름 번역 정보가 추가되었습니다.
```json
"characters": [
  {
    "character_id": "...",
    "static": {
      "name": "원문 이름",
      "name_i18n": {     // 신규
        "ko": "...",
        "en": "...",
        "ja": "...",
        "zh": "..."
      },
      ...
    }
  }
]
```

## 프론트엔드 작업 요청사항
1. 추출 API 호출 시 유저가 선택/입력한 `genre`가 있다면 Request Body에 포함시켜 주세요.
2. 프론트엔드 UI(콘텐츠 상세 페이지, 캐릭터 소개 등)에서 다국어 표시가 필요한 경우, API 응답을 기다리지 말고 **Firestore에서 직접 구독(Subscribe)하여 `_i18n` 객체의 데이터를 적절히 바인딩**해 주시기 바랍니다.

추가적인 문의사항이 있으시면 언제든지 말씀해 주세요!

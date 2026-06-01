# 프론트엔드 작업지시서 — v2.8 다국어 지원

## 개요

앱 UI 언어와 게임 내 AI 응답 언어를 독립적으로 설정할 수 있는 다국어 지원 기능입니다.

| 구분 | 설명 | 지원 언어 |
|---|---|---|
| **UI 언어** (`ui_language`) | 앱 인터페이스 텍스트 언어 | ko / en / ja / zh |
| **게임 언어** (`game_language`) | AI가 생성하는 장면·대화·힌트 텍스트 언어 | ko / en / ja / zh |

두 설정은 독립적입니다. 예: UI는 한국어, 게임은 영어로 플레이 가능.

---

## 1. API

### 1-1. 언어 설정 변경

```
PATCH /api/v1/auth/language
Authorization: Bearer {token}
Content-Type: application/json
```

**Request body** (둘 다 optional, 변경할 항목만 전송)

```json
{
  "ui_language": "en",
  "game_language": "ja"
}
```

**Response**

```json
{
  "message": "언어 설정이 변경되었습니다.",
  "ui_language": "en",
  "game_language": "ja"
}
```

**에러**

| 코드 | 사유 |
|---|---|
| 400 | 지원하지 않는 언어 코드 |
| 401 | 인증 실패 |

---

### 1-2. 현재 언어 설정 조회

기존 `GET /api/v1/auth/me` 응답에 언어 필드 포함됩니다.

```json
{
  "uid": "...",
  "nickname": "...",
  "ui_language": "ko",
  "game_language": "ko",
  ...
}
```

---

## 2. 지원 언어 코드

| 코드 | 언어 | 표시명 (예시) |
|---|---|---|
| `ko` | 한국어 | 한국어 |
| `en` | 영어 | English |
| `ja` | 일본어 | 日本語 |
| `zh` | 중국어 | 中文 |

---

## 3. 프론트엔드 구현 가이드

### 3-1. 앱 초기화

로그인 후 `/auth/me` 응답에서 `ui_language`, `game_language`를 로컬 상태(또는 전역 스토어)에 저장합니다.

```ts
// 예시 (React/Next.js)
const { ui_language, game_language } = await fetchMe();
i18n.changeLanguage(ui_language);        // UI i18n 라이브러리에 적용
store.setGameLanguage(game_language);    // 게임 언어는 별도 상태로 관리
```

---

### 3-2. 언어 설정 화면

**위치**: 설정(Settings) > 언어 설정

**UI 구성**

```
[ UI 언어 ]
  ○ 한국어
  ○ English
  ○ 日本語
  ○ 中文

[ 게임 언어 ]
  ○ 한국어
  ○ English
  ○ 日本語
  ○ 中文
```

**저장 플로우**

1. 선택 변경 즉시 또는 "저장" 버튼 탭 시 `PATCH /auth/language` 호출
2. 응답 성공 시 로컬 상태 업데이트
3. `ui_language` 변경 시 i18n 라이브러리 즉시 재적용

---

### 3-3. UI i18n 처리

백엔드는 UI 텍스트 번역을 제공하지 않습니다.  
프론트엔드에서 i18n 라이브러리(i18next, react-intl 등)로 직접 처리하세요.

번역이 필요한 항목:
- 화면 제목, 버튼, 레이블
- 에러 메시지 (백엔드 에러 메시지는 한국어로 옵니다 — 프론트에서 코드 기반 매핑 필요)
- 온보딩, 도움말 텍스트

---

### 3-4. 게임 언어 처리

게임 언어는 **세션 시작 시 자동 적용**됩니다. 프론트엔드에서 게임 API에 별도로 언어 파라미터를 전달할 필요 없습니다.

백엔드 동작:
1. `POST /api/v1/game/start` 호출 시 유저의 `game_language`를 세션에 저장
2. 이후 모든 AI 생성 텍스트(장면, 대화, 힌트)가 해당 언어로 반환됨
3. 세션 도중 언어를 변경해도 **현재 세션에는 적용되지 않음** — 다음 세션부터 적용

> 세션 도중 언어 변경을 지원하려면 별도 기획 필요 (현재 미지원)

---

### 3-5. 언어별 폰트 처리

| 언어 | 권장 폰트 |
|---|---|
| ko | Pretendard, Noto Sans KR |
| en | Inter, Roboto |
| ja | Noto Sans JP, Hiragino |
| zh | Noto Sans SC, PingFang SC |

`ui_language`에 따라 CSS `font-family` 또는 Tailwind 폰트 클래스를 동적으로 적용하세요.

---

## 4. 신규 유저 기본값

신규 가입 유저의 기본 언어는 `ko` (한국어)입니다.  
온보딩에서 언어 선택을 제공하거나, 디바이스 로케일을 감지해 초기값으로 사용하는 것을 권장합니다.

```ts
// 디바이스 로케일 감지 예시
const deviceLocale = navigator.language.slice(0, 2); // "ko", "en", "ja", "zh"
const supported = ["ko", "en", "ja", "zh"];
const defaultLang = supported.includes(deviceLocale) ? deviceLocale : "ko";

await patchLanguage({ ui_language: defaultLang, game_language: defaultLang });
```

---

## 5. 체크리스트

- [ ] `GET /auth/me` 응답에서 `ui_language`, `game_language` 파싱
- [ ] i18n 라이브러리에 ko / en / ja / zh 번역 리소스 추가
- [ ] 설정 화면 — UI 언어 선택 UI 구현
- [ ] 설정 화면 — 게임 언어 선택 UI 구현
- [ ] `PATCH /auth/language` 연동
- [ ] `ui_language` 변경 시 i18n 즉시 재적용
- [ ] 언어별 폰트 동적 적용
- [ ] 온보딩 또는 첫 실행 시 디바이스 로케일 기반 초기값 설정
- [ ] 게임 세션 도중 언어 변경 불가 안내 문구 추가 (선택)

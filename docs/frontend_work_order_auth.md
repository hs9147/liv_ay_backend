# 프론트엔드 작업지시서 — 인증 (전화·구글·애플·성인)

> 브랜치: `claude/jolly-bardeen-h4kER`  
> 작성일: 2026-06-01

---

## 1. 개요

Firebase Auth 기반의 4가지 인증 흐름을 구현합니다.  
백엔드는 **Firebase ID 토큰**만 신뢰하며, 별도 자체 세션·쿠키는 없습니다.

| 인증 종류 | 처리 주체 | 백엔드 변경 |
|---|---|---|
| 이메일/비밀번호 가입 | Firebase SDK | 없음 (기존 유지) |
| 구글 로그인 | Firebase SDK (Google Sign-In) | `POST /register` 멱등 처리 |
| 애플 로그인 | Firebase SDK (Sign in with Apple) | `POST /register` 멱등 처리 |
| 전화번호 인증 | Firebase SDK (Phone Auth) | `POST /phone-verify` 바디 제거 |
| 성인 인증 | 앱 내부 (PASS/NICE SDK) | 없음 (기존 유지) |

---

## 2. 구글 / 애플 로그인

### 흐름

```
① Firebase SDK Google/Apple Sign-In
② Firebase ID 토큰 발급
③ POST /api/v1/auth/register  ← 최초 가입 & 재로그인 모두 동일하게 호출
④ 응답 확인 → 홈 화면 이동
```

> **변경 포인트:** `POST /register`가 이제 **멱등(idempotent)**합니다.  
> 기존 유저가 재로그인 시 호출해도 `409` 없이 `200`이 반환됩니다.  
> 매 로그인마다 `/register`를 호출해도 안전합니다.

### Request

```
POST /api/v1/auth/register
Authorization: Bearer {Firebase ID Token}
Content-Type: application/json
```

```ts
interface RegisterRequest {
  nickname: string;   // 최초 가입 시 입력받은 닉네임, 재로그인 시 임의값 가능 (무시됨)
  device_id?: string; // 기기 고유 ID (ATT 동의 시 IDFA, 없으면 생략)
}
```

### Response `200`

```ts
interface RegisterResponse {
  message: string; // "회원가입 완료"
  uid: string;
}
```

### 구현 가이드

```ts
// Google Sign-In 예시 (Firebase SDK v9+)
const provider = new GoogleAuthProvider();
const result = await signInWithPopup(auth, provider);
const token = await result.user.getIdToken();

await api.post('/auth/register', {
  nickname: result.user.displayName ?? '유저',
  device_id: getDeviceId(),
}, { headers: { Authorization: `Bearer ${token}` } });
```

```ts
// Apple Sign-In 예시
// ⚠️ Apple은 최초 로그인 시에만 사용자 이름을 제공합니다.
//    최초 응답에서 displayName을 저장해 두세요.
const provider = new OAuthProvider('apple.com');
provider.addScope('email');
provider.addScope('name');
const result = await signInWithPopup(auth, provider);
const token = await result.user.getIdToken();

await api.post('/auth/register', {
  nickname: result.user.displayName ?? '유저', // 재로그인 시 null일 수 있음
  device_id: getDeviceId(),
}, { headers: { Authorization: `Bearer ${token}` } });
```

---

## 3. 전화번호 인증

### 흐름

```
① 현재 로그인된 Firebase 유저에 전화번호를 연결
   → Firebase Phone Auth SDK로 OTP 발송 및 검증
② 계정에 전화번호 연결 (linkWithPhoneNumber)
③ 토큰 강제 갱신 (getIdToken(true))
   → 갱신된 토큰에 phone_number claim 포함
④ POST /api/v1/auth/phone-verify  ← 바디 없음, 토큰만 전송
⑤ 응답 확인 → 인증 완료 처리
```

> **변경 포인트:** 기존 `{ phone_number: string }` 바디를 **제거**합니다.  
> 전화번호는 Firebase 토큰에서 추출하므로 별도 전송 불필요.

### Request

```
POST /api/v1/auth/phone-verify
Authorization: Bearer {갱신된 Firebase ID Token}
```

바디 없음.

### Response `200`

```ts
interface PhoneVerifyResponse {
  message: string;
  reward_granted: boolean; // true: 50코인 지급됨
  coin_balance?: number;   // reward_granted=true 일 때만 존재
}
```

### Error

| 코드 | 상황 | 처리 |
|---|---|---|
| `400` | 토큰에 전화번호 없음 (OTP 미완료 또는 토큰 갱신 누락) | "전화번호 인증을 다시 시도해 주세요" |
| `409` | 이미 인증된 번호 또는 타 계정에서 사용 중 | "인증할 수 없는 번호입니다. 다른 번호를 사용해 주세요." |

### 구현 가이드

```ts
import {
  PhoneAuthProvider,
  linkWithPhoneNumber,
  RecaptchaVerifier,
} from 'firebase/auth';

// Step 1: OTP 발송
const recaptchaVerifier = new RecaptchaVerifier(auth, 'recaptcha-container', { size: 'invisible' });
const confirmationResult = await linkWithPhoneNumber(auth.currentUser, phoneNumber, recaptchaVerifier);

// Step 2: OTP 검증 (사용자가 입력한 코드)
await confirmationResult.confirm(otpCode);

// Step 3: 토큰 강제 갱신 (phone_number claim 포함)
const freshToken = await auth.currentUser.getIdToken(true);

// Step 4: 백엔드 호출 (바디 없음)
const res = await api.post('/auth/phone-verify', null, {
  headers: { Authorization: `Bearer ${freshToken}` },
});

if (res.data.reward_granted) {
  showToast(`50코인이 지급되었습니다! 잔액: ${res.data.coin_balance}`);
}
```

> **주의:** `linkWithPhoneNumber`는 이미 다른 계정에 연결된 전화번호를 사용하면 `auth/credential-already-in-use` 에러를 Firebase SDK 레벨에서 반환합니다. 이 경우 백엔드 호출 없이 오류를 표시하세요.

---

## 4. 성인 인증

### 흐름

```
① PASS / NICE 등 외부 본인인증 SDK 호출 (앱 내부 처리)
② 인증 완료 후 POST /api/v1/auth/adult-verify 호출
③ 응답 확인 → NSFW 콘텐츠 표시 허용
```

기존과 동일하며 백엔드 변경 없음.

### Request

```
POST /api/v1/auth/adult-verify
Authorization: Bearer {Firebase ID Token}
```

바디 없음.

### Response `200`

```ts
interface AdultVerifyResponse {
  message: string;
  is_adult_verified: true;
}
```

---

## 5. 공통 — 토큰 관리

### 매 요청마다 최신 토큰 사용

Firebase ID 토큰은 1시간 후 만료됩니다. Firebase SDK의 `onIdTokenChanged` 또는 `getIdToken()`을 활용하세요.

```ts
// Axios 인터셉터 예시
api.interceptors.request.use(async (config) => {
  const user = auth.currentUser;
  if (user) {
    const token = await user.getIdToken(); // 만료 임박 시 자동 갱신
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});
```

> `getIdToken(true)` (강제 갱신)은 **전화번호 연결 직후**에만 사용하세요.  
> 일반 API 호출에서는 `getIdToken()` (캐시 사용)으로 충분합니다.

### 401 처리

```ts
api.interceptors.response.use(null, async (error) => {
  if (error.response?.status === 401) {
    // 토큰 만료: 강제 갱신 후 재시도 1회
    const token = await auth.currentUser?.getIdToken(true);
    if (token) {
      error.config.headers.Authorization = `Bearer ${token}`;
      return api.request(error.config);
    }
    // 갱신 실패 → 로그아웃
    await signOut(auth);
    router.push('/login');
  }
  return Promise.reject(error);
});
```

---

## 6. 로그인 화면 UX 체크리스트

- [ ] 구글 로그인 버튼 → `signInWithPopup(GoogleAuthProvider)` → `POST /register`
- [ ] 애플 로그인 버튼 → `signInWithPopup(OAuthProvider('apple.com'))` → `POST /register`
  - [ ] 최초 로그인 시 `displayName` 로컬 저장 (재로그인 시 `null`)
- [ ] 이메일 가입 → Firebase `createUserWithEmailAndPassword` → `POST /register`
- [ ] 이미 가입된 유저가 재로그인 → `POST /register` 그대로 호출 (멱등)
- [ ] 전화번호 인증 버튼 (마이페이지)
  - [ ] `linkWithPhoneNumber` OTP 흐름 구현
  - [ ] OTP 확인 후 `getIdToken(true)` 강제 갱신
  - [ ] `POST /phone-verify` 바디 없이 호출
  - [ ] 50코인 지급 토스트 표시
- [ ] 성인 인증 버튼 (마이페이지)
  - [ ] 외부 SDK 완료 후 `POST /adult-verify`
  - [ ] 완료 후 NSFW 토글 활성화

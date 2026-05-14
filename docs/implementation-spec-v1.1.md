# Liv-ay 백엔드 구체적 구현 명세서 (v1.1)

> **작성:** 프로젝트 책임자 코드 리뷰 + 실제 코드 검증 기반 (2026-05-05)
> **대상:** `hs9147/liv_ay_backend`
> **개발 브랜치:** `claude/implementation-guidelines-3MFiw`
> **이전 문서:** `documents/work-order-v1.md` → 본 문서(v2.0)로 대체
> **연계 문서:** `liv_ay_frontend` 레포의 `implementation-spec-v2.md`

---

## 0. 현황 확인 (2026-05-05 실제 코드 검증)

v1.0 업무지시서에서 지목한 결함 중 일부는 **이미 현재 브랜치에 수정 완료**되어 있다.

### 이미 해결된 항목 (재작업 불필요)

| # | 항목 | 상태 |
|---|------|------|
| F1 | `app/main.py` admin 라우터 미등록 | ✅ 이미 `app.include_router(admin.router, prefix="/api/v1")` 존재 |
| F3 | CORS `allow_origins=["*"]` | ✅ 이미 `settings.origins_list` 사용 |

### 신규 발견 결함 + 미구현 기능 (이번 Sprint 대상)

| # | Severity | 증상 |
|---|----------|------|
| BE-FIX-1 | P0 | `app/routes/content.py`에 `/content/{id}/publish` 엔드포인트 없음 → 프론트 `publishContent()` 호출 시 404 |
| BE-FIX-2 | P1 | 닉네임 변경 엔드포인트 부재 (`PATCH /auth/nickname`) |
| BE-FIX-3 | P1 | 성인 인증 엔드포인트 부재 (`POST /auth/adult-verify`) |
| BE-FIX-4 | P1 | 탈퇴 24시간 후 자동 삭제 트리거 부재 (Cloud Scheduler용 `POST /admin/execute-withdrawals`) |
| BE-FIX-5 | P0 | `get_user_public()`이 `ad_no_expiry` 미반환 → 프론트에서 광고 off 상태 인식 불가 |

---

## 1. BE-FIX-1: UGC 퍼블리시 엔드포인트 추가 [P0]

**배경:** 프론트 `ugc_creation_screen.dart`가 평가 점수 ≥ 60 이후 `POST /content/{id}/publish`를 호출하지만, 백엔드에 해당 엔드포인트 없음. `evaluate_content`가 점수 ≥ 60 시 자동 퍼블리시하는 로직이 있으나, 프론트에서 명시적 퍼블리시 단계를 분리해 UX(작가 의지 확인)를 구현했으므로 엔드포인트를 추가한다.

### 파일 1: `app/routes/content.py`

기존 `POST /{content_id}/evaluate` 라우터 아래에 추가:

```python
@router.post("/{content_id}/publish")
async def publish_content(
    content_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Client = Depends(get_db),
):
    """
    수동 퍼블리시: evaluate 후 점수 ≥ 60인 콘텐츠를 작가가 직접 공개
    - evaluate_content의 auto_publish 경로와 별개로 작가 의지를 반영
    - 점수 < 60 이거나 본인이 아니면 거부
    """
    svc = ContentService(db)
    try:
        return svc.publish_content(content_id, current_user.uid)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
```

### 파일 2: `app/services/content_service.py`

`ContentService` 클래스에 메서드 추가:

```python
def publish_content(self, content_id: str, uid: str) -> dict:
    """
    수동 퍼블리시
    - 작가 본인만 가능
    - eval_score >= 60 이어야 함
    - 이미 퍼블리시된 경우 멱등 처리 (200 반환)
    """
    from datetime import datetime, timezone
    pub_ref = self.db.collection("contents_public").document(content_id)
    doc = pub_ref.get()
    if not doc.exists:
        raise ValueError("Content not found")
    data = doc.to_dict()
    if data.get("author_uid") != uid:
        raise PermissionError("Not the content author")
    if data.get("is_published"):
        return {"message": "이미 퍼블리시된 작품입니다.", "content_id": content_id}
    score = data.get("eval_score") or 0
    if score < 60:
        raise ValueError(f"평가 점수 부족 (현재 {score}점, 최소 60점 필요)")

    now = datetime.now(timezone.utc)
    pub_ref.update({
        "is_published": True,
        "published_at": now,
        "updated_at": now,
    })
    return {
        "message": "콘텐츠가 퍼블리시되었습니다.",
        "content_id": content_id,
        "published_at": now.isoformat(),
    }
```

### 검증
```
POST /api/v1/content/{id}/publish  (작가 토큰)
  → 200 {"message": "콘텐츠가 퍼블리시되었습니다.", ...}
  → eval_score < 60 이면 400 "평가 점수 부족..."
  → 타인 토큰이면 403
  → 이미 퍼블리시된 경우 200 (멱등)
```

---

## 2. BE-FIX-2: 닉네임 변경 엔드포인트 추가 [P1]

### 파일 1: `app/routes/auth.py`

`POST /withdraw` 위에 추가:

```python
class NicknameUpdateRequest(BaseModel):
    nickname: str


@router.patch("/nickname")
async def update_nickname(
    body: NicknameUpdateRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    닉네임 변경
    - 2~20자 이내
    - 30일에 1회만 변경 가능
    - 변경 내역은 nickname_changed_at으로 추적
    """
    svc = get_user_service()
    try:
        return svc.update_nickname(current_user.uid, body.nickname)
    except ValueError as e:
        raise HTTPException(status_code=429, detail=str(e))
```

### 파일 2: `app/services/user_service.py`

`UserService` 클래스에 메서드 추가 (`request_withdraw` 위):

```python
def update_nickname(self, uid: str, new_nickname: str) -> dict:
    """닉네임 변경 (30일 1회 제한, 2~20자)"""
    nickname = new_nickname.strip()
    if len(nickname) < 2 or len(nickname) > 20:
        raise ValueError("닉네임은 2~20자 이내여야 합니다.")

    user_ref = self._user_ref(uid)
    data = user_ref.get().to_dict() or {}

    last_changed = data.get("nickname_changed_at")
    if last_changed and isinstance(last_changed, datetime):
        if (_now() - last_changed) < timedelta(days=30):
            days_left = 30 - (_now() - last_changed).days
            raise ValueError(
                f"닉네임은 30일에 1회만 변경 가능합니다. ({days_left}일 후 변경 가능)"
            )

    user_ref.update({
        "nickname": nickname,
        "nickname_changed_at": _now(),
        "updated_at": _now(),
    })
    logger.info(f"Nickname updated: {uid} → {nickname}")
    return {"message": "닉네임이 변경되었습니다.", "nickname": nickname}
```

### 검증
```
PATCH /api/v1/auth/nickname  {"nickname": "새닉네임"}
  → 200 {"message": "닉네임이 변경되었습니다.", "nickname": "새닉네임"}
  → 재호출 시 429 "30일에 1회만 변경 가능..."
  → 1자 닉네임 → 429 "2~20자 이내여야 합니다."
```

---

## 3. BE-FIX-3: 성인 인증 엔드포인트 추가 [P1]

**배경:** `users/{uid}.is_adult_verified` 필드가 이미 스키마에 존재하나, 이를 `True`로 설정하는 엔드포인트 없음. 실제 외부 PASS/NICE 인증 연동은 P2(후속 백로그)이고, 지금은 클라이언트가 외부 인증 SDK 완료 후 이 엔드포인트를 호출하면 플래그만 변경.

### 파일 1: `app/routes/auth.py`

```python
@router.post("/adult-verify")
async def adult_verify(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    성인 인증 완료 처리
    - 외부 PASS/NICE 인증 SDK 완료 후 앱에서 호출
    - 현재는 플래그만 업데이트 (실제 외부 검증은 P2 백로그)
    - 이미 인증된 경우 멱등 처리 (200)
    """
    svc = get_user_service()
    svc.mark_adult_verified(current_user.uid)
    return {"message": "성인 인증이 완료되었습니다.", "is_adult_verified": True}
```

### 파일 2: `app/services/user_service.py`

`update_nickname` 아래에 추가:

```python
def mark_adult_verified(self, uid: str) -> None:
    """성인 인증 완료 표시"""
    self._user_ref(uid).update({
        "is_adult_verified": True,
        "adult_verified_at": _now(),
        "updated_at": _now(),
    })
    logger.info(f"Adult verified: {uid}")
```

### 검증
```
POST /api/v1/auth/adult-verify
  → 200 {"message": "성인 인증이 완료되었습니다.", "is_adult_verified": true}
  → GET /api/v1/auth/me → is_adult_verified: true
```

---

## 4. BE-FIX-4: 탈퇴 자동 실행 트리거 [P1]

**배경:** `user_service.execute_withdraw`가 구현되어 있지만 호출 엔드포인트 없음. Cloud Scheduler가 매시간 `/api/v1/admin/execute-withdrawals`를 호출하도록 한다.

### 파일: `app/routes/admin.py`

기존 어드민 엔드포인트들 아래에 추가:

```python
from datetime import datetime, timedelta, timezone
from app.services.user_service import UserService


@router.post("/execute-withdrawals")
async def execute_pending_withdrawals(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Client = Depends(get_db),
):
    """
    탈퇴 보류 24시간 경과 계정 삭제 실행
    - Cloud Scheduler: 매시간 호출
    - 관리자 또는 Cloud Scheduler 서비스 계정만 호출 가능
    - withdraw_requested_at이 24시간 이상 경과한 계정 일괄 처리
    """
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin only")

    svc = UserService(db)

    # withdraw_requested_at이 24시간 이상 된 계정 조회
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    docs = (
        db.collection("users")
        .where("withdraw_requested_at", "<=", cutoff)
        .where("is_withdrawn", "==", False)
        .get()
    )

    processed = []
    errors = []
    for doc in docs:
        uid = doc.id
        try:
            svc.execute_withdraw(uid)
            processed.append(uid)
        except Exception as e:
            errors.append({"uid": uid, "error": str(e)})
            logger.error(f"execute_withdraw failed for {uid}: {e}")

    return {
        "processed": len(processed),
        "errors": len(errors),
        "processed_uids": processed,
        "error_details": errors,
    }
```

### Cloud Scheduler 설정 (배포 후)

```bash
gcloud scheduler jobs create http withdraw-executor \
  --location=asia-northeast3 \
  --schedule="0 * * * *" \
  --uri="https://YOUR-CLOUD-RUN-URL/api/v1/admin/execute-withdrawals" \
  --http-method=POST \
  --oidc-service-account-email=scheduler-sa@PROJECT_ID.iam.gserviceaccount.com
```

### 검증 (E2E 시나리오)

1. 일반 유저 토큰으로 `POST /auth/withdraw` → 200 + `scheduled_deletion_at` 응답
2. 24시간 미경과 상태에서 어드민이 `POST /admin/execute-withdrawals` 호출 → `processed: 0` (해당 유저 미포함)
3. 24시간 미경과 시 유저가 `DELETE /auth/withdraw` → 정상 사용 복귀
4. 24시간 경과 시뮬레이션 (테스트: Firestore에서 `withdraw_requested_at`을 25시간 전으로 수정)
5. 어드민이 `POST /admin/execute-withdrawals` → `processed: 1`, `errors: 0`
6. Firestore `users/{uid}` 확인:
   - `is_withdrawn: true`
   - `nickname: "탈퇴한 사용자"`
   - `email: null`, `phone_number: null`, `device_id: null`
7. 해당 계정 재로그인 시도 → Firebase Auth `disabled` → 차단
8. **24시간 미경과 계정은 처리되지 않아야 함** (쿼리 조건 `withdraw_requested_at <= now - 24h`로 보장)

---

## 5. BE-FIX-5: get_user_public 응답 보강 [P0]

**배경:** 프론트 `user_provider`가 광고 off 만료 시각(`ad_no_expiry`)을 사용하지만 `/auth/me` 응답에 미포함되어 항상 `null`로 인식됨.

### 파일: `app/services/user_service.py`

`get_user_public` 메서드 수정:

**Before:**
```python
def get_user_public(self, uid: str) -> dict:
    data = self.get_user_profile(uid)
    return {
        "uid": data["uid"],
        "nickname": data.get("nickname"),
        "subscription_plan": data.get("subscription", {}).get("plan", "free"),
        "creator_grade": data.get("creator_grade", {}).get("grade", "player"),
        "coin": data.get("credits", {}).get("coin", 0),
        "gem": data.get("credits", {}).get("gem", 0),
        "is_adult_verified": data.get("is_adult_verified", False),
        "is_reward_eligible": data.get("is_reward_eligible", False),
    }
```

**After:**
```python
def get_user_public(self, uid: str) -> dict:
    data = self.get_user_profile(uid)
    credits = data.get("credits", {}) or {}
    sub = data.get("subscription", {}) or {}
    daily = data.get("daily_status", {}) or {}
    ad_no_expiry = credits.get("ad_no_expiry")
    return {
        "uid": data["uid"],
        "nickname": data.get("nickname"),
        "subscription_plan": sub.get("plan", "free"),
        "subscription_expires_at": sub.get("expires_at").isoformat()
            if isinstance(sub.get("expires_at"), datetime) else None,
        "coin": credits.get("coin", 0),
        "gem": credits.get("gem", 0),
        "ad_no_expiry": ad_no_expiry.isoformat()
            if isinstance(ad_no_expiry, datetime) else None,
        "ad_watch_count": daily.get("ad_watch_count", 0),
        "is_adult_verified": data.get("is_adult_verified", False),
        "is_reward_eligible": data.get("is_reward_eligible", False),
        "withdraw_requested_at": data.get("withdraw_requested_at").isoformat()
            if isinstance(data.get("withdraw_requested_at"), datetime) else None,
        "nickname_changed_at": data.get("nickname_changed_at").isoformat()
            if isinstance(data.get("nickname_changed_at"), datetime) else None,
    }
```

### 검증
```
GET /api/v1/auth/me
  → 응답에 ad_no_expiry, ad_watch_count, withdraw_requested_at,
    nickname_changed_at, subscription_expires_at 모두 포함
```

---

## 6. P2 백로그 (이번 Sprint 제외)

- `_verify_google_play` / `_verify_app_store` 실제 영수증 검증 — Mock 유지
- Google Play Developer API + 서비스계정 키 시크릿 매니저 등록
- App Store Server API JWT 서명
- `_is_duplicate_order` 트랜잭션 강화
- 일일 예산 80% 도달 시 Slack/이메일 알림
- `tests/` 디렉토리로 단위/통합 테스트 분리
- 외부 PASS/NICE 성인 인증 SDK 연동 (현재는 플래그만 변경)

---

## 7. 변경하지 말 것 (헌법 조항)

- `app/services/game_service.py.next_scene` — 코인 선차감 + AI → Firestore write → 실패 시 rollback
- `app/services/credit_engine.py` — Firestore 트랜잭션 기반 잔액 관리
- `app/services/monitor_service.py` — 서버 예산 상한 차단
- `app/core/dependencies.py.get_current_user` — Custom claims 우선 + Firestore fallback
- `firestore.rules` — 모든 쓰기 차단 (서버 통제 헌법)
- `auth/phone-verify`의 모호한 에러 메시지 (어뷰징 정보 차단)

---

## 8. 작업 실행 순서 (백엔드 단독 기준)

### Day 1 — P0 즉시 수정
1. **BE-FIX-1**: content.py + content_service.py `/publish` 엔드포인트
2. **BE-FIX-5**: user_service.py `get_user_public()` 응답 필드 추가
3. 커밋: `fix: add publish endpoint, expand /auth/me response fields`

### Day 2 — P1 기능 추가
4. **BE-FIX-2**: 닉네임 변경
5. **BE-FIX-3**: 성인 인증
6. **BE-FIX-4**: 탈퇴 자동 실행 트리거
7. 커밋: `feat: nickname change, adult verify, withdrawal scheduler trigger`

### Day 3 — 검증
8. `uvicorn app.main:app --reload` → `/docs`에서 신규 엔드포인트 5개 확인
9. 본 문서 6번(검증 시나리오) E2E 통과
10. Cloud Run 재배포 + Cloud Scheduler 잡 등록

---

## 9. 핵심 파일 인덱스 (수정 대상)

| 파일 | 변경 내용 |
|------|----------|
| `app/routes/content.py` | `POST /{id}/publish` 추가 |
| `app/routes/auth.py` | `PATCH /nickname`, `POST /adult-verify` 추가 |
| `app/routes/admin.py` | `POST /execute-withdrawals` 추가 |
| `app/services/content_service.py` | `publish_content()` 추가 |
| `app/services/user_service.py` | `update_nickname()`, `mark_adult_verified()`, `get_user_public()` 보강 |

---

## 10. 프론트엔드 연계 (참조)

본 문서의 변경은 다음 프론트엔드 작업과 짝을 이룬다 (`liv_ay_frontend` 레포 `implementation-spec-v2.md` 참조):

- BE-FIX-1 → FE의 UGC 퍼블리시 버튼 (이미 호출 코드 존재, BE 추가만으로 동작)
- BE-FIX-2/3 → FE 마이페이지 닉네임 변경 / 성인 인증 UI
- BE-FIX-5 → FE `user_provider` 필드 매핑 수정 (광고 off 인식)

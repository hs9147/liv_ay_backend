# 캐릭터 3D를 참조로 사용하는 이미지·비디오 생성

캐릭터 전신 이미지 한 장에서 FAL Trellis 2로 GLB를 만들고, 기본 `client` 모드에서는
Studio 브라우저 GPU가 전신 네 방향과 각 방향의 상반신 PNG를 만든다. **전용 작업 서버,
Blender, Cloud Tasks는 필요 없다.** 작가/관리자가 렌더를 확인하고 실제 정면을
선택해 적용하면 장면 이미지와 비디오 키프레임이 그 PNG를 캐릭터 참조로 사용한다.
비디오는 기존 `키프레임 → img2vid → TTS 합성`을 유지한다.

```mermaid
flowchart LR
  Image[캐릭터 전신 이미지] --> Job[media-api: 작업 생성]
  Job --> FAL[FAL Trellis 2]
  FAL --> GLB[GCS: GLB]
  GLB --> Browser[Studio WebGL: 8개 PNG]
  Browser --> Validate[media-api: ZIP·PNG·권한·해시 검증]
  Validate --> Review[8개 PNG 검수·정면 선택]
  Review --> Ref[승인한 캐릭터 참조]
  Ref --> Scene[장면 이미지 AI]
  Ref --> Keyframe[비디오 키프레임 AI]
  Keyframe --> Video[img2vid + TTS]
```

## API

모든 주소는 **media-api의 `/api/v1`** 기준이며 Firebase ID 토큰을 사용한다.
3D 생성·재개·접수 복구는 관리자 전용이다. 생성 비용은 운영 계정의 FAL 비용이며,
아직 정하지 않은 사용자 젬 가격을 임의로 차감하지 않는다. 비공개 콘텐츠도 관리자가
생성할 수 있지만 조회·적용·참조 해제·자산 삭제는 해당 콘텐츠의 작가 또는 관리자만 가능하다.

| 메서드·경로 | 동작 |
|---|---|
| `POST /model3d/characters` | `{content_id, character_id, resolution:1024, seed:0}` → 202, 작업 ID |
| `GET /model3d/jobs/{job_id}` | 상태, GLB URL, PNG URL, 원본 변경 여부 확인. 읽기만 수행 |
| `POST /model3d/jobs/{job_id}/advance` | client 모드: 기존 FAL 요청 상태를 한 번 조회하고 완료 시 GLB 보관. pending 유료 접수는 관리자만 가능 |
| `GET /model3d/jobs/{job_id}/model` | 작가/관리자 인증 후 GLB 바이너리. `private, no-store`, 브라우저는 저장소 다운로드 토큰 대신 이 경로 사용 |
| `PUT /model3d/jobs/{job_id}/renders?model_sha256=...&profile=three-186-v1` | `application/zip`, 정확히 8개 PNG. 검증·일괄 저장 뒤 ready 전환 |
| `POST /model3d/jobs/{job_id}/apply` | `{front_view:"front"}`. `front/left/back/right` 중 실제 얼굴 방향 선택 |
| `POST /model3d/jobs/{job_id}/resume` | 기존 FAL 요청/저장 GLB부터 재개. 새 유료 생성 없음 |
| `POST /model3d/jobs/{job_id}/recover` | `{provider_request_id:"..."}`. 접수 응답 유실 시 기존 FAL 요청 연결 |
| `DELETE /model3d/contents/{content_id}/characters/{character_id}/binding` | 3D 참조 적용 해제 |
| `DELETE /model3d/jobs/{job_id}` | 적용 해제 후 해당 작업의 GLB·PNG 삭제. 생성 이력은 중복 방지용으로 유지 |

장면 이미지·비디오는 기존 요청에 `reference_mode`를 추가할 수 있다.

```json
{
  "session_id": "...",
  "scene_id": "...",
  "style": "anime",
  "reference_mode": "model3d"
}
```

- `auto` (기본): 활성화됐고 승인된 최신 3D 참조가 있으면 사용. 없으면 기존 캐릭터 이미지.
- `image`: 기존 전신·클로즈업 이미지 사용.
- `model3d`: 선택된 모든 캐릭터에 승인된 최신 3D가 있어야 한다. 부족하면 **젬 차감 전에 실패**.

응답과 미디어 보관함의 `reference_model_ids`에 사용한 모델 ID를 기록한다. 입력의
`front/rear` 위치는 화면상 전경/후경이며 모델의 앞/뒤 방향으로 해석하지 않는다.
현재는 승인한 정면과 상반신 렌더를 쓴다. 리깅·새 포즈·표정·걷기 생성은 포함하지 않는다.
AI의 이미지/영상 출력은 렌더를 참조하므로 모델 외형과 프레임 간 일치도를 보장하지 않는다.

## 작업 저장과 복구

`character_models_3d`는 작업 상태·원본 URL·FAL request_id·GLB·렌더를 보관한다.
`character_model_3d_bindings`는 콘텐츠/캐릭터별 승인된 참조를 보관한다. 콘텐츠의 static
스키마를 확장하지 않아 기존 추출·편집 저장이 모델 필드를 지우는 문제를 피한다.

작업 ID는 콘텐츠·캐릭터·원본 이미지 URL·모델·해상도·seed·렌더 버전의 해시다.
같은 요청을 다시 보내면 같은 작업을 반환한다. **다른 seed는 의도적인 새 유료 생성**이다.
Firestore transaction lease가 중복 실행·업로드를 막는다. client 모드는 생성 접수를 백엔드에서
하고, Studio의 명시적 상태 확인 버튼이 기존 요청을 한 번씩 진행시킨다. 탭을 닫아도 FAL
작업은 유지된다. 작업 ID를 보관하고 다시 불러와 `advance`하면 이어서 수집한다.
탭이 닫힌 동안 결과를 자동 수집하는 무인 배치 기능은 제공하지 않는다.
선택적인 blender 모드에서만 Cloud Tasks가 중단된 작업을 재전송한다.
완료 자산은 조건부 생성으로 한 번만 저장해 재시도 때 다운로드 토큰이 바뀌지 않는다.

외부 submit 전에 `submitting`을 저장한다. 응답을 잃거나 이 상태에서 프로세스가 종료되면
`submission_unknown`으로 정지한다. FAL 대시보드에서 기존 request_id를 찾아 `recover`한다.
FAL 상태 대기는 같은 request_id로 재개하며, 렌더 실패는 저장된 GLB부터 재개한다.
원본 캐릭터 이미지가 교체되면 승인된 바인딩도 자동으로 무효 처리되고 `auto`는 기존 이미지로
돌아간다. 새 원본으로 모델을 만든 뒤 다시 검수·적용한다.

GCS 경로는 `model3d/{author_uid}/{content_id}/{character_id}/{job_id}/`다.
client GLB는 최대 32MiB(Blender 모드는 128MiB), 외부 URI 없는 GLB2만 허용한다.
모델 다운로드는 FAL 미디어 호스트로 제한한다. 모델 SHA-256과 렌더 프로필은 서버가 정한다.
ZIP은 최대 16MiB, 내부 PNG는 각각 2MiB, 정확한 파일명 8개, 512×768 RGBA여야 한다.
중복 파일명·외부 경로·빈 alpha·암호화·과대 압축 해제 크기를 거부하고 PNG 메타데이터를 제거한다.
번들 해시별 경로로 저장하여 부분 실패 뒤 다른 결과의 이미지가 섞이지 않게 한다.
8개 저장 및 원본 재검사 후에만 `ready`로 전환하며, 업로드만으로 참조를 승인하지 않는다.
`render_origin=client_unverified`는 GLB와 렌더의 의미적 일치를 서버가 증명하지 않았다는 뜻이다.
작가/관리자가 직접 검수하고 apply해야 AI 참조가 된다. 완료된 번들은 재업로드로 교체하지 않는다.
Blender 대안은 별도 프로세스에서 자동 스크립트 실행을 끄고 API 키 없이 실행한다.
자산은 명시적 삭제 전까지 보관한다. Firestore TTL만 설정하면 GCS가 고아가 되므로
이 컬렉션에 TTL 삭제를 설정하지 않는다. 콘텐츠 삭제 뒤 남은 자산도 관리자가 작업 ID로
삭제할 수 있다. 활성 모델은 참조 해제 후 삭제한다.

## 기본 배포: 프론트 렌더

1. 백엔드 `MODEL3D_RENDERER=client`를 유지한다. `MODEL3D_WORKER_URL`은 비워도 된다.
2. 기능 사용 시 `MODEL3D_ENABLED`, `MODEL3D_REFERENCES_ENABLED`를 활성화하고 media-api 배포.
3. Studio 빌드 환경에 `VITE_MEDIA_API_URL`을 설정한다. 기존 Firebase 로그인 토큰을 재사용한다.
   media-api의 `STUDIO_ALLOWED_ORIGINS`에 실제 Studio 출처가 있어야 한다. 모델과 ZIP은
   인증된 media-api를 거쳐 저장소 CORS 확대나 외부 생성 키 노출이 필요 없다.
4. Studio `/model3d`에서 관리자가 실제 콘텐츠/캐릭터 ID로 생성한다(Studio 노드 ID와 다름).
5. 작업 ID를 보관하고 상태 확인 → 브라우저 렌더 → 8장 검수 → 정면 선택 → 적용한다.
6. 이미지/비디오 생성의 `reference_model_ids`와 외형 일치도를 유료 샘플에서 별도 확인한다.

기능 플래그는 저장소 기본값에서 비활성이다. 이 구현/오프라인 테스트는 운영 배포를 뜻하지 않는다.
Three.js는 렌더 버튼에서 지연 로딩한다. 한 WebGL2 컨텍스트, pixel ratio 1, 최대 50만 정점으로
제한하고 8장을 순차 추출한 후 geometry/material/texture/ImageBitmap/context를 해제한다.
탭 숨김·중단·context loss 시 발행하지 않으며 같은 GLB로 재시도한다. 서버와 브라우저의
고정 카메라·조명·색상 프로필은 `three-186-v1`이며 변경 시 버전을 올려야 한다.
고사양 GPU 필수라는 뜻은 아니며 실제 캐릭터·저사양 기기·Safari 성능은 별도 측정해야 한다.

Android·iOS 앱도 동일한 `three-186-v1` 프로필과 인증 API를 사용한다. 앱에 내장된
렌더러를 시스템 WebView에서 실행하며, 인증 토큰은 Flutter에만 둔다. 모바일 구현·빌드·
오프라인 통합 테스트 절차는 frontend 저장소의 `docs/model3d-mobile.md`를 참고한다.

## 선택 배포: Blender 무인 렌더

`MODEL3D_RENDERER=blender`인 새 작업에만 아래 자원이 필요하다. 기존 작업의 renderer는
생성 시 고정되어 모드 변경으로 이미 접수된 요청이 새 유료 요청으로 바뀌지 않는다.

기존 `media-api`는 2 vCPU/2GiB를 유지한다. 새 worker는 4 vCPU/8GiB,
동시 1, 최소 0/최대 2, 요청 900초다. 자체 GPU는 필요 없다.
작업 큐는 동시 2, 초당 1, 최대 20회 재시도로 제한한다. 실제 복잡한 모델의 렌더 시간과
메모리는 운영 샘플에서 측정해야 하며 기본 렌더 제한은 180초다.

1. 검증한 배포 브랜치에서 `./deploy-model3d.sh` 실행. worker·큐·최소 IAM을 준비한다.
2. 출력된 worker URL을 `env.production.yaml`의 `MODEL3D_WORKER_URL`에 설정한다.
3. `MODEL3D_ENABLED`와 `MODEL3D_REFERENCES_ENABLED`를 `"true"`로 바꾸고 `./deploy-media.sh` 실행.
4. 미인증 worker 호출이 거절되는지 확인한다. 관리자 토큰으로 캐릭터 한 명 생성 후
   GLB/8개 PNG/Firestore 기록을 확인하고 렌더를 시각 검수한다.
5. `apply` 후 `reference_mode:model3d`로 이미지·비디오를 생성하고 `reference_model_ids` 및
   외형 일치도를 확인한다. 기능 중지는 두 활성화 설정을 `"false"`로 바꿔 media-api를 배포한다.

worker는 Cloud Run IAM과 기존 `verify_internal_caller`를 모두 거친다.
Cloud Tasks의 OIDC audience와 worker의 custom audience는 `liv-ay-internal`로 동일하다.
FAL 키는 기존 `fal-api-key` 시크릿을 재사용한다. 작업 본문에는 자격 증명이나 원본 이미지가 없다.

공식 외부 계약:
[Trellis 2 API](https://fal.ai/models/fal-ai/trellis-2/api),
[FAL queue](https://fal.ai/docs/documentation/model-apis/inference/queue),
[Cloud Tasks create](https://docs.cloud.google.com/tasks/docs/reference/rest/v2/projects.locations.queues.tasks/create),
[Cloud Run custom audience](https://docs.cloud.google.com/run/docs/configuring/custom-audiences).

## 검증

```sh
.venv/bin/python -m pytest -q tests/test_model3d.py tests/test_model3d_generation.py
docker build -f Dockerfile.model3d -t livay-model3d-verify:local .
```

`tests/model3d_render_fixture.py`는 Blender에서 합성 캐릭터 GLB를 만드는 오프라인 검증용이다.
실제 Blender import→8개 PNG 렌더와 외부 API의 mock 계약 검증은 서로 다른 증거다.
실제 FAL 3D 생성 및 유료 이미지·비디오 E2E를 실행하지 않았다면 완료됐다고 보고하지 않는다.

Studio 검증:

```sh
npm test
npm run typecheck
npm run lint
npm run build
npx playwright install chromium
npm run test:model3d:browser
```

브라우저 테스트는 외부 네트워크를 차단하고 합성 GLB에 내장 텍스처를 넣어 실제 WebGL2로
8장 생성 → PNG 인코딩 → ZIP → 인증 헤더를 포함한 HTTP 업로드를 검증한다. 생성 API·인증·
저장소는 대역이며 유료 E2E가 아니다. `test-results`의 ZIP과 화면 PNG를 CI에 보관한다.
로컬 설치 Chrome은 `MODEL3D_CHROME_PATH`로 지정할 수 있다. SwiftShader로 재현성을 확보하므로
이 결과를 실기기 GPU 성능 수치로 해석하면 안 된다.

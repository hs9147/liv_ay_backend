# liv_ay_backend

Liv-ay 계열의 서버 코드 전부. **저장소는 하나인데 배포는 다섯이다** — 도메인별로
서로 다른 Cloud Run 서비스가 이 저장소의 서로 다른 entrypoint를 띄운다.

| 서비스 | entrypoint | 이미지 | 배포 | 누가 부르나 |
|---|---|---|---|---|
| `liv-ay-backend` (app-api) | `app.main:app` → `entrypoints/app_api.py` | `Dockerfile` | `cloudbuild.yaml` (자동) | `liv_ay_frontend` |
| `liv-ay-studio-api` | `entrypoints/studio_api.py` | `Dockerfile.studio` | `./deploy-studio.sh` | `liv_ay_studio` |
| `liv-ay-media-api` | `entrypoints/media_api.py` | `Dockerfile.media` | `./deploy-media.sh` | `liv_ay_frontend` (직접) |
| `liv-ay-universe-api` | `entrypoints/universe_api.py` | `Dockerfile.universe` | `./deploy-universe.sh` | `liv_ay_universe` |
| `liv-ay-world-api` | `entrypoints/world_api.py` | `Dockerfile.world` | `./deploy-world.sh` | `liv_ay_world` |

**자동 배포는 app-api 하나뿐이다.** 나머지 넷은 손으로 올린다. 공용 코드(`app/shared`,
`app/core`)를 고쳤으면 그것을 쓰는 단위를 전부 다시 배포해야 한다 — 자동 배포가
끝났다는 것과 그 변경이 올라갔다는 것은 다른 말이다. 절차는
[docs/operations-checklist.md](./docs/operations-checklist.md)에 있다.

## 구조

```
app/
  entrypoints/   배포 단위별 앱 조립. 어떤 라우터를 마운트하는지가 여기서 갈린다.
  domains/       game · content · media · commerce · trust · studio · world
  shared/        도메인이 공유하는 서비스(크레딧·검열·표식·발행 포트 등)
  core/          설정 · Firebase · 인증 · 멱등성 · 관측
  models/ utils/ 공용 계약과 도구
```

**도메인은 서로를 직접 import 하지 않는다.** 규칙과 동결된 기존 위반 목록이
[`.importlinter`](./.importlinter)에 있고, 새 교차 import는 여기서 막힌다.
동결 목록에 줄을 더하는 변경은 경계를 새로 허무는 것이다.

## 개발

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pytest                 # 전체 (913건)
.venv/bin/lint-imports           # 도메인 경계 계약 (3 kept, 0 broken이어야 한다)
```

로컬 서버 기동·GCP 자격 설정은 [docs/DEV_SETUP.md](./docs/DEV_SETUP.md).

`requirements.txt`는 **로컬 합본**이다. 배포 이미지는 각 Dockerfile이
`requirements/{base,ai,audio,media}.txt`에서 필요한 것만 고른다.

## 계약

보드게임 정의 스키마는 이 저장소가 만들지 않는다. `liv_ay_contract`가 정본이고
여기로 **벤더링**된다:

```bash
python3 sync_contract.py ../liv_ay_contract
```

복사본(`app/domains/studio/contract/`)이 고정된 산출물이고, 이 스크립트만이 그것을
바꾸며, 어느 버전에서 왔는지를 `VERSION`이 적는다(현재 `1.4.0`). 같은 규약을 studio
(`scripts/sync-contract.mjs`)와 runtime
(`Packages/com.livay.runtime/Tools~/sync-schema.py`)도 쓴다.

## 문서

| 문서 | 내용 |
|---|---|
| [operations-checklist.md](./docs/operations-checklist.md) | **배포 전후 점검·운영 리스크.** 다섯 단위를 어떤 순서로 올리는가 |
| [DEV_SETUP.md](./docs/DEV_SETUP.md) | 로컬 개발 환경 |
| [liv-ay-final-architecture.md](./docs/liv-ay-final-architecture.md) | 아키텍처 |
| [a2a-integration-design-v1.0.md](./docs/a2a-integration-design-v1.0.md) | A2A 연동 설계 |
| [media-api-split-review-v1.0.md](./docs/media-api-split-review-v1.0.md) | media-api 분리 근거와 남은 B단계 |
| [debug_fields.md](./docs/debug_fields.md) · [frontend_warning_message_spec.md](./docs/frontend_warning_message_spec.md) | 응답 필드·경고 메시지 계약 |

`docs/` 안의 `HANDOVER_*`, `work-order-*`, `*-spec-v1.x`, `PROJECT_STATUS.md`는
**지나간 기록이다** — 그때의 판단을 남겨 둔 것이지 지금의 사양이 아니다. 현재
동작은 코드와 `tests/`가 정본이다.

## 라이선스

[LICENSE](./LICENSE) 참조.

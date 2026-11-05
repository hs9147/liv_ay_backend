# GCP 비용 제어

## 최소 인스턴스

`deploy.sh`, `deploy-{media,studio,universe,world}.sh`, `cloudbuild.yaml`은
서비스 최소값 `--min=0`과 revision 최소값 `--min-instances=0`을 함께 지정한다.
자동 배포는 별도 인라인 Cloud Build 트리거이므로 저장소 파일 수정만으로 바뀌지 않는다.
2026-10-20에 실제 트리거 5개도 두 플래그를 포함하도록 수정하고 다시 조회해 확인했다.

현재 서비스에 적용하려면 다음 명령을 서비스별로 실행하고 설정을 재조회한다.

```sh
gcloud run services update liv-ay-backend \
  --project=liv-ay --region=us-central1 --min=0 --min-instances=0 --quiet
```

2026-10-20 실행은 `BILLING_DISABLED`로 실패했다. 결제 비활성화를 임의로 해제하지 않았다.
따라서 현재 운영 backend의 최소값 1이 0으로 바뀌었다고 해석하면 안 된다.

## 용량 기준 이력 정리

정본과 정기 실행은 `chofam-deploy/gcp`로 이관했다.
이 디렉터리의 `registry_budget.py`는 기존 명령 호환을 위해 정본으로 위임하며,
backend는 더 이상 별도 정리 구현이나 정기 실행을 소유하지 않는다.
상세 설치·상태 확인은 `../../chofam-deploy/gcp/README.md`를 따른다.

```sh
# 기본값은 조회·계획 출력만 수행한다.
python3 ops/registry_budget.py --project liv-ay --project cho-fam

# 사용자가 승인한 자동 정리 실행.
python3 ops/registry_budget.py --project liv-ay --project cho-fam \
  --limit-bytes 536870912 --max-deletes 100 --apply
```

두 프로젝트가 같은 결제 계정에 연결되어 있는지 확인한 후, 모든 리전의 모든
Registry 저장량을 합산한다. 512 MiB를 초과할 때만 Docker 이력을 오래된 순서로 삭제한다.
다른 패키지 형식의 용량도 합계에 포함하지만 삭제하지 않는다. 계정에 프로젝트를 추가하면
명령과 예약 작업의 대상도 함께 추가해야 한다. 현재 지정된 프로젝트 밖의 사용량까지
발견하는 계정 전체 리소스 검색 기능은 없다.

다음 이미지는 보호한다.

- Cloud Run 트래픽이 있는 revision, 태그가 있는 revision, 최신 생성/준비 revision.
- 현재 job과 완료되지 않은 job execution에서 참조하는 이미지.
- 이미지 경로별 최신 버전, 최근 60분 내 업로드·변경된 이미지, `keep-` 태그가 있는 이미지.
- 보호된 multi-architecture 이미지의 하위 manifest.

삭제 전 모든 프로젝트의 조회가 성공해야 한다. 진행 중인 Cloud Build가 있으면 미루고,
각 삭제 직전에 운영 참조·태그·용량을 다시 조회한다. 레이어 공유 때문에 개별 이미지
크기를 빼는 방식으로 용량을 추정하지 않는다. 실행당 삭제 상한은 100개다.

조회 실패는 `aborted`, 빌드 진행 중은 `deferred_active_build`, 보호 이미지나 다른 패키지,
삭제 상한 또는 용량 반영 지연 때문에 한도에 도달하지 못한 경우는 `budget_unmet`으로
출력한다. 이 경우 보호 규칙을 완화하지 않는다. 실행 간격·보호 이미지·과금 집계 때문에
무료 한도나 청구액 0원을 강제 보장하는 장치는 아니다.

2026-10-20에 호스트 LaunchAgent `com.chofam.gcp-limit-monitor`로 정기 실행을
이관했고, 기존 Codex 예약(ID `gcp`)은 중지했다. 호스트와 사용자 세션 및 기존 GCP 인증이
필요하며 Codex 앱은 필요하지 않다. 결제가 복구되면 남아 있는 최소 인스턴스 변경을
재시도하고 자동 정리한다. 결제 연결·권한·API 활성 상태를 임의로 변경하지 않는다.

실제 정리 실행은 `cho-fam` Registry 조회의 `BILLING_DISABLED` 때문에 삭제 전에
중단됐다. 실제 삭제 개수는 0개다.

## 검증

```sh
.venv/bin/python -m pytest -q tests/test_registry_budget.py
```

한도 아래에서 미삭제, 기본 dry run, 운영 digest/tag·최신 이미지·multiarch 보호,
설정 밖 이미지 거부, 불완전 조회 중단, 동시 빌드 시 연기, 실제 용량 재조회 후 중단,
보호 이미지가 한도를 초과할 때 미달 보고, 삭제 상한을 검증한다.

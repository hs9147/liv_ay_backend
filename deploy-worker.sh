#!/bin/bash
# ④ livay-export-worker 배포 — Cloud Run **Job** (서비스가 아니다).
# 전제: deploy.sh(최초 배포)로 프로젝트/SA/시크릿이 이미 준비되어 있다.
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
JOB_NAME="liv-ay-export-worker"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"   # 기존 SA 재사용 (동일 데이터 계층 접근, ADC 그대로)
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/export-worker:latest"

# **PARALLELISM=1이 설계의 일부다.** 실행이 하나뿐이면 잡을 두고 다투는 일이 없어서
# 트랜잭션 임차가 필요 없다. 올리려면 임차부터 다시 설계해야 한다.
PARALLELISM=1
TASKS=1
# 인코딩은 5초 영상에 1.7 vCPU-초 / 최대 211MB(실측). app-api(512Mi)로는 두 건이
# 안 되지만 여기는 잡이라 넉넉히 준다.
MEMORY=2Gi
CPU=2
TASK_TIMEOUT=600s
MAX_RETRIES=1
ENV_VARS_FILE="env.production.yaml"
SECRETS="\
GCP_PROJECT_ID=liv-ay-project-id:latest,\
GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest"

step() { echo; echo "[$1] $2"; }

step 1 "이미지 빌드/푸시 (Dockerfile.worker — base + media)"
BUILD_CONFIG="$(mktemp)"
cat > "${BUILD_CONFIG}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: [build, -f, Dockerfile.worker, -t, ${IMAGE}, .]
images: [${IMAGE}]
EOF
gcloud builds submit --region="${REGION}" --project "${PROJECT_ID}" \
  --config "${BUILD_CONFIG}" .
rm -f "${BUILD_CONFIG}"

step 2 "Cloud Run Job 배포: ${JOB_NAME}"
# 이미 있으면 update, 없으면 create — 둘 다 되게 한다.
if gcloud run jobs describe "${JOB_NAME}" --region "${REGION}" >/dev/null 2>&1; then
  ACTION="update"
else
  ACTION="create"
fi
gcloud run jobs "${ACTION}" "${JOB_NAME}" \
  --image "${IMAGE}" \
  --region "${REGION}" \
  --service-account "${SA_EMAIL}" \
  --parallelism "${PARALLELISM}" \
  --tasks "${TASKS}" \
  --memory "${MEMORY}" \
  --cpu "${CPU}" \
  --task-timeout "${TASK_TIMEOUT}" \
  --max-retries "${MAX_RETRIES}" \
  --env-vars-file "${ENV_VARS_FILE}" \
  --set-secrets "${SECRETS}"

step 3 "완료"
cat <<'MSG'
한 번 돌려보기:
  gcloud run jobs execute liv-ay-export-worker --region us-central1

주기 실행(Cloud Scheduler) — 아직 안 걸려 있다면:
  gcloud scheduler jobs create http liv-ay-export-worker-tick \
    --location us-central1 --schedule "* * * * *" \
    --uri "https://us-central1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/PROJECT_ID/jobs/liv-ay-export-worker:run" \
    --http-method POST --oauth-service-account-email SA_EMAIL

1분 주기면 다운로드를 누른 사람이 평균 30초 기다린다. 그게 길면 접수 때 잡을
직접 실행하는 쪽으로 바꾼다(google-cloud-run 의존성 + Jobs 실행 권한이 는다).
MSG

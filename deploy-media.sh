#!/bin/bash
# ③ livay-media-api 배포 스크립트 — 별도 Cloud Run 서비스 (총괄 확정 2026-08)
# 전제: deploy.sh(최초 배포)로 프로젝트/SA/시크릿이 이미 준비되어 있다.
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-media-api"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"   # 기존 SA 재사용 (동일 데이터 계층 접근, ADC 그대로)
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/media-api:latest"

# **인코딩에 맞춘 사이징이다.** 표식 굽기 하나가 최대 211MB / 1.7 vCPU-초를 쓴다(실측).
# CONCURRENCY를 낮게 두는 것이 이 서비스를 나눈 이유의 절반이다 — app-api의 80을
# 그대로 쓰면 나눈 의미가 없다. 코드에도 세마포어가 하나 더 있다.
MIN_INSTANCES=0
MAX_INSTANCES=5
MEMORY=2Gi
CPU=2
TIMEOUT=300s
CONCURRENCY=4
ENV_VARS_FILE="env.production.yaml"
SECRETS="\
GCP_PROJECT_ID=liv-ay-project-id:latest,\
GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest,\
FAL_API_KEY=fal-api-key:latest,\
SELF_MODEL_TOKEN=self-model-token:latest,\
SUPABASE_URL=supabase-url:latest,\
SUPABASE_KEY=supabase-key:latest"

step() { echo; echo "[$1] $2"; }

step 1 "이미지 빌드/푸시 (Dockerfile.media — base + media)"
BUILD_CONFIG="$(mktemp)"
cat > "${BUILD_CONFIG}" <<CFG
steps:
  - name: gcr.io/cloud-builders/docker
    args: [build, -f, Dockerfile.media, -t, ${IMAGE}, .]
images: [${IMAGE}]
CFG
gcloud builds submit --region="${REGION}" --project "${PROJECT_ID}" \
  --config "${BUILD_CONFIG}" .
rm -f "${BUILD_CONFIG}"

step 2 "Cloud Run 배포: ${SERVICE_NAME}"
gcloud run deploy "${SERVICE_NAME}" \
  --image "${IMAGE}" \
  --region "${REGION}" \
  --service-account "${SA_EMAIL}" \
  --min=0 \
  --min-instances "${MIN_INSTANCES}" \
  --max-instances "${MAX_INSTANCES}" \
  --memory "${MEMORY}" \
  --cpu "${CPU}" \
  --timeout "${TIMEOUT}" \
  --concurrency "${CONCURRENCY}" \
  --env-vars-file "${ENV_VARS_FILE}" \
  --set-secrets "${SECRETS}" \
  --allow-unauthenticated

step 3 "완료"
echo "URL: $(gcloud run services describe ${SERVICE_NAME} --region ${REGION} --format='value(status.url)')"
echo "확인: curl \$URL/health"
echo
echo "앱: --dart-define=MEDIA_API_BASE_URL=<위 URL>/api/v1"
echo "비우면 앱은 API_BASE_URL(app-api)로 계속 부른다 — 배포 전에도 안 깨진다."
echo
echo "백엔드: env.production.yaml 의 MEDIA_API_URL 을 <위 URL>/api/v1 로 채우고"
echo "app-api를 다시 배포하면, 멀티 배경 풀 굽기가 이쪽으로 넘어온다."
echo "그때까지는 app-api가 예전처럼 직접 굽는다 — 순서를 틀려도 안 깨진다."

#!/bin/bash
# ⑤ livay-universe-api 배포 스크립트 — 별도 Cloud Run 서비스 (분산 체제 v1.0 §5 적용)
# 전제: deploy.sh(최초 배포)로 프로젝트/SA/시크릿이 이미 준비되어 있다.
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-universe-api"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"   # 기존 SA 재사용 (동일 데이터 계층 접근, ADC 그대로)
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/universe-api:latest"

# 읽기 중심 경량 워크로드. app-api보다 작게 잡는다 — 여기서 도는 것은 목록·상세·평가뿐이고,
# 무거운 것은 전부 app-api에 남아 있다.
MIN_INSTANCES=0
MAX_INSTANCES=5
MEMORY=512Mi
CPU=1
TIMEOUT=60s
CONCURRENCY=80
ENV_VARS_FILE="env.production.yaml"
# Firestore만 쓴다. Supabase도 AI provider도 여기서는 부르지 않으므로 마운트하지 않는다 —
# 안 쓰는 시크릿을 붙여 두면 나중에 누가 쓰기 시작해도 아무도 모른다.
SECRETS="\
GCP_PROJECT_ID=liv-ay-project-id:latest,\
GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest"

step() { echo; echo "[$1] $2"; }

step 1 "이미지 빌드/푸시 (Dockerfile.universe — base 의존성만)"
BUILD_CONFIG="$(mktemp)"
cat > "${BUILD_CONFIG}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: [build, -f, Dockerfile.universe, -t, ${IMAGE}, .]
images: [${IMAGE}]
EOF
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
echo "universe 앱: --dart-define=LIVAY_UNIVERSE_API_URL=<위 URL>"
echo "Unity 런타임: NetworkBoot.BaseUrl = <위 URL>"

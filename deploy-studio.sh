#!/bin/bash
# ② livay-studio-api 배포 스크립트 — 별도 Cloud Run 서비스 (분산 체제 v1.0 Step 1)
# 전제: deploy.sh(최초 배포)로 프로젝트/SA/시크릿이 이미 준비되어 있다.
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-studio-api"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"   # 기존 SA 재사용 (동일 데이터 계층 접근)
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/studio-api:latest"

# 경량 CRUD + 잡 접수 워크로드 — 소규모 독립 스케일 (분산 체제 §2 배포 단위 ②)
MIN_INSTANCES=0
MAX_INSTANCES=5
MEMORY=512Mi
CPU=1
# 이관은 한 작품에서 노드 수백 개를 세운다. 60초로는 서버가 끝까지 만들고도 클라이언트가
# 먼저 끊겨 "이관하지 못했습니다"로 보였다 — 노드는 이미 생긴 채로. 여유를 둔다.
TIMEOUT=300s
CONCURRENCY=80
ENV_VARS_FILE="env.production.yaml"
# studio-api 시크릿. v3.0: 씬 원문·RAG가 Supabase라 SUPABASE_* 필수(node_graph_service가
# self.sb를 하드 호출 — 미마운트 시 씬 생성/발행 크래시). AI 생성·번역 시 Vertex/이미지
# provider 시크릿도 app-api와 동일하게 추가한다.
SECRETS="\
GCP_PROJECT_ID=liv-ay-project-id:latest,\
GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest,\
SUPABASE_URL=supabase-url:latest,\
SUPABASE_KEY=supabase-key:latest"

step() { echo; echo "[$1] $2"; }

step 1 "이미지 빌드/푸시 (Dockerfile.studio — base 의존성만)"
BUILD_CONFIG="$(mktemp)"
cat > "${BUILD_CONFIG}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: [build, -f, Dockerfile.studio, -t, ${IMAGE}, .]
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

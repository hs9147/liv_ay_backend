#!/bin/bash
# ⑥ livay-world-api 배포 스크립트 — 별도 Cloud Run 서비스 (liv_ay_world ADR-019)
# 전제: deploy.sh(최초 배포)로 프로젝트/SA/시크릿이 이미 준비되어 있다.
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-world-api"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"   # 기존 SA 재사용 (동일 데이터 계층 접근, ADC 그대로)
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/world-api:latest"

# 호출자는 liv_ay_world Unity 앱 하나다. 하는 일은 이벤트 보고 수신(작은 본문, 기본 5초
# 주기)과 세계 레지스트리 문서 1~2건 읽기/쓰기뿐이므로 universe-api와 같은 크기로 잡는다.
MIN_INSTANCES=0
MAX_INSTANCES=5
MEMORY=512Mi
CPU=1
TIMEOUT=60s
CONCURRENCY=80
ENV_VARS_FILE="env.production.yaml"
# Firestore만 쓴다. Supabase도 AI provider도 여기서는 부르지 않으므로 마운트하지 않는다.
# GCS_BUCKET_NAME은 이 서비스가 쓰지 않지만 `Settings`가 필수로 요구하므로(config.py의
# `Field(...)`) 없으면 부팅에서 죽는다 — 쓰임이 아니라 부팅 조건으로 넣는다.
SECRETS="\
GCP_PROJECT_ID=liv-ay-project-id:latest,\
GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest"

step() { echo; echo "[$1] $2"; }

step 1 "이미지 빌드/푸시 (Dockerfile.world — base 의존성만)"
BUILD_CONFIG="$(mktemp)"
cat > "${BUILD_CONFIG}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: [build, -f, Dockerfile.world, -t, ${IMAGE}, .]
images: [${IMAGE}]
EOF
gcloud builds submit --region="${REGION}" --project "${PROJECT_ID}" \
  --config "${BUILD_CONFIG}" .
rm -f "${BUILD_CONFIG}"

step 2 "Cloud Run 배포: ${SERVICE_NAME}"
# --allow-unauthenticated: 인증은 앱 계층에서 Firebase ID Token을 자체 검증한다
# (서버 분산 규칙 3). Cloud Run IAM으로 막으면 Unity 클라이언트가 붙을 수 없다.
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
echo "Unity 앱: EventReportDriver.BaseUrl = <위 URL>"
echo
echo "콜드 스타트를 걱정하지 않아도 된다 — 전송이 실패하면 클라이언트가 커서를"
echo "전진시키지 않고 다음 주기에 같은 구간을 다시 보낸다(서버가 toSeq를 문서 ID로"
echo "쓰므로 멱등). min-instances를 0으로 둔 근거다."

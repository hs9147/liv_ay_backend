#!/bin/bash
# Liv-ay 백엔드: e2-micro VM에서 이미지 빌드 후 Cloud Run 배포
#
# e2-micro는 amd64 아키텍처라 --platform 지정 없이 빌드해도 Cloud Run과 아키텍처가
# 일치한다 (Apple Silicon Mac 등 로컬 환경에서 겪는 크로스 빌드/에뮬레이션 문제 회피용).
# e2-micro 자체는 이미지 빌드 전용이며, 서비스는 계속 Cloud Run에서 실행된다.
#
# 실행 전:
#   1. e2-micro VM에 이 저장소를 clone
#   2. gcloud auth login && gcloud config set project YOUR_PROJECT_ID
#   3. 최초 1회 설정(API 활성화/서비스 계정/시크릿/버킷)은 deploy.sh로 미리 완료되어 있어야 함
#      (이 스크립트는 빌드 + Cloud Run 배포만 수행한다)

set -euo pipefail

# ── 설정 — Cloud Run 배포 값은 deploy.sh/cloudbuild.yaml과 반드시 동일하게 유지할 것 ──
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-backend"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/backend:latest"

# **유휴 비용 0** (총괄 확정 2026-08). 모든 배포 단위가 `min-instances=0`이다 —
# 트래픽이 없을 때 돈이 나가지 않는다. 대가는 콜드 스타트이고, 그건 감수한다.
# 되돌리려면 세 곳을 같이 본다: deploy.sh · deploy-e2.sh · cloudbuild.yaml.
MIN_INSTANCES=0
MAX_INSTANCES=10
MEMORY=512Mi
CPU=1
TIMEOUT=100s
CONCURRENCY=80
ENV_VARS_FILE="env.production.yaml"   # 비밀 아닌 프로덕션 env (provider/model 등)
SECRETS="\
GCP_PROJECT_ID=liv-ay-project-id:latest,\
GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest,\
REPLICATE_API_TOKEN=replicate-api-token:latest,\
FAL_API_KEY=fal-api-key:latest,\
MAIL_API_KEY=mail-api-key:latest,\
MAIL_TEMPLATE_ID_VERIFY=mail-template-id-verify:latest,\
SUPABASE_URL=supabase-url:latest,\
SUPABASE_KEY=supabase-key:latest,\
ANDROID_PACKAGE_NAME=android-package-name:latest,\
GOOGLE_PLAY_KEY_JSON=google-play-key-json:latest,\
APPLE_BUNDLE_ID=apple-bundle-id:latest,\
APPLE_API_KEY_ID=apple-api-key-id:latest,\
APPLE_API_ISSUER_ID=apple-api-issuer-id:latest,\
APPLE_API_PRIVATE_KEY=apple-api-private-key:latest,\
KLING_API_KEY=kling-api-key:latest,\
KLING_SECRET_KEY=kling-secret-key:latest,\
ELEVENLABS_API_KEY=elevenlabs-api-key:latest"

step() { echo; echo "[$1] $2"; }

echo "==============================="
echo "Liv-ay 백엔드: e2-micro 빌드 → Cloud Run 배포"
echo "Project: $PROJECT_ID"
echo "Region:  $REGION"
echo "==============================="

# ── 1. Docker 설치 확인 ────────────────────────────────────
step "1/4" "Docker 확인..."
if ! command -v docker &> /dev/null; then
  echo "  Docker 미설치 — 설치 중..."
  curl -fsSL https://get.docker.com | sh
  sudo usermod -aG docker "$USER"
  echo "  ⚠️  Docker 그룹 권한 적용을 위해 재로그인(재접속) 후 다시 실행하세요."
  exit 0
else
  echo "  Docker 이미 설치됨"
fi

# ── 2. 스왑 확인 (e2-micro는 RAM 1GB — 이미지 빌드 중 OOM 방지) ──
step "2/4" "스왑 확인..."
if [ "$(swapon --show | wc -l)" -eq 0 ]; then
  echo "  스왑 없음 — 2GB 스왑 파일 생성 중..."
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo "  스왑 생성 완료 (재부팅 후에도 유지하려면 /etc/fstab에 등록 필요)"
else
  echo "  스왑 이미 존재"
fi

# ── 3. Docker 이미지 빌드 & 푸시 (e2-micro=amd64 네이티브라 --platform 불필요) ──
step "3/4" "Docker 이미지 빌드..."
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet
docker build -t "$IMAGE" .
docker push "$IMAGE"
echo "  Image: $IMAGE"

# ── 4. Cloud Run 배포 ─────────────────────────────────────
step "4/4" "Cloud Run 배포..."
gcloud run deploy "$SERVICE_NAME" \
  --image="$IMAGE" \
  --region="$REGION" \
  --platform=managed \
  --allow-unauthenticated \
  --min-instances="$MIN_INSTANCES" \
  --max-instances="$MAX_INSTANCES" \
  --memory="$MEMORY" \
  --cpu="$CPU" \
  --timeout="$TIMEOUT" \
  --concurrency="$CONCURRENCY" \
  --env-vars-file="$ENV_VARS_FILE" \
  --set-secrets="$SECRETS" \
  --service-account="$SA_EMAIL" \
  --quiet

SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" \
  --region="$REGION" --format='value(status.url)')

echo ""
echo "==============================="
echo "✅ 배포 완료"
echo "Service URL: $SERVICE_URL"
echo "Health:      $SERVICE_URL/health"
echo "==============================="

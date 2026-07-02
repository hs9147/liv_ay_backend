#!/bin/bash
# Liv-ay 백엔드 최초 배포 스크립트
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="asia-northeast3"
SERVICE_NAME="liv-ay-backend"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
BUCKET_NAME="liv-ay-assets-${PROJECT_ID}"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/backend:latest"

# Cloud Run 런타임 설정 — cloudbuild.yaml(CI 배포)과 반드시 동일하게 유지할 것
MIN_INSTANCES=1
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
SMTP_HOST=smtp-host:latest,\
SMTP_USER=smtp-user:latest,\
SMTP_PASSWORD=smtp-password:latest,\
SUPABASE_URL=supabase-url:latest,\
SUPABASE_KEY=supabase-key:latest,\
ANDROID_PACKAGE_NAME=android-package-name:latest,\
GOOGLE_PLAY_KEY_JSON=google-play-key-json:latest,\
APPLE_SHARED_SECRET=apple-shared-secret:latest,\
APPLE_BUNDLE_ID=apple-bundle-id:latest,\
APPLE_API_KEY_ID=apple-api-key-id:latest,\
APPLE_API_ISSUER_ID=apple-api-issuer-id:latest,\
APPLE_API_PRIVATE_KEY=apple-api-private-key:latest,\
KLING_API_KEY=kling-api-key:latest,\
KLING_SECRET_KEY=kling-secret-key:latest,\
ELEVENLABS_API_KEY=elevenlabs-api-key:latest"

ENABLE_APIS=(
  run.googleapis.com
  cloudbuild.googleapis.com
  artifactregistry.googleapis.com
  firestore.googleapis.com
  secretmanager.googleapis.com
  storage.googleapis.com
  aiplatform.googleapis.com
)

IAM_ROLES=(
  roles/datastore.user
  roles/storage.objectAdmin
  roles/secretmanager.secretAccessor
  roles/aiplatform.user
  roles/logging.logWriter
)

# name value 쌍 — REPLACE_ME는 배포 후 실제 값으로 교체
SECRET_SEEDS=(
  "liv-ay-project-id|${PROJECT_ID}"
  "liv-ay-gcs-bucket|${BUCKET_NAME}"
  "replicate-api-token|REPLACE_ME"
  "fal-api-key|REPLACE_ME"
  "smtp-host|REPLACE_ME"
  "smtp-user|REPLACE_ME"
  "smtp-password|REPLACE_ME"
  # RAG (Supabase 벡터 스토어)
  "supabase-url|REPLACE_ME"
  "supabase-key|REPLACE_ME"
  # 인앱결제 검증 (Google Play / App Store)
  "android-package-name|REPLACE_ME"
  "google-play-key-json|REPLACE_ME"
  "apple-shared-secret|REPLACE_ME"
  "apple-bundle-id|REPLACE_ME"
  "apple-api-key-id|REPLACE_ME"
  "apple-api-issuer-id|REPLACE_ME"
  "apple-api-private-key|REPLACE_ME"
  # 비디오/TTS 대체 provider
  "kling-api-key|REPLACE_ME"
  "kling-secret-key|REPLACE_ME"
  "elevenlabs-api-key|REPLACE_ME"
)

step() { echo; echo "[$1] $2"; }

echo "==============================="
echo "Liv-ay 백엔드 배포 시작"
echo "Project: $PROJECT_ID"
echo "Region:  $REGION"
echo "==============================="

# ── 1. API 활성화 ──────────────────────────────────────────
step "1/8" "API 활성화..."
gcloud services enable "${ENABLE_APIS[@]}" --quiet

# ── 2. Artifact Registry 저장소 생성 ──────────────────────
step "2/8" "Artifact Registry 생성..."
gcloud artifacts repositories create "$REPO_NAME" \
  --repository-format=docker \
  --location="$REGION" \
  --description="Liv-ay Docker images" \
  --quiet 2>/dev/null || echo "  (이미 존재)"

# ── 3. 서비스 계정 생성 + 권한 부여 ───────────────────────
step "3/8" "서비스 계정 생성..."
gcloud iam service-accounts create "$SA_NAME" \
  --display-name="Liv-ay Backend Service Account" \
  --quiet 2>/dev/null || echo "  (이미 존재)"

for ROLE in "${IAM_ROLES[@]}"; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA_EMAIL" \
    --role="$ROLE" \
    --quiet
done
echo "  서비스 계정 권한 설정 완료"

# ── 4. Secret Manager 시크릿 생성 ─────────────────────────
step "4/8" "Secret Manager 시크릿 초기화..."
create_secret_if_not_exists() {
  local name=$1 value=$2
  if ! gcloud secrets describe "$name" --quiet 2>/dev/null; then
    echo -n "$value" | gcloud secrets create "$name" --data-file=- --quiet
    echo "  Created: $name"
  else
    echo "  Exists: $name (skip)"
  fi
}

for SEED in "${SECRET_SEEDS[@]}"; do
  create_secret_if_not_exists "${SEED%%|*}" "${SEED#*|}"
done
echo "  ⚠️  Secret Manager에서 REPLACE_ME 값을 실제 API 키로 교체하세요"

# ── 5. Cloud Storage 버킷 생성 ────────────────────────────
step "5/8" "Cloud Storage 버킷 생성..."
gsutil mb -p "$PROJECT_ID" -c STANDARD -l "$REGION" "gs://$BUCKET_NAME" 2>/dev/null \
  || echo "  (이미 존재)"
gsutil iam ch allUsers:objectViewer "gs://$BUCKET_NAME"
echo "  Bucket: gs://$BUCKET_NAME"

# ── 6. Firestore 인덱스 배포 ──────────────────────────────
step "6/8" "Firestore 인덱스 배포..."
if [ -f "firestore.indexes.json" ]; then
  echo "  firebase deploy --only firestore:indexes 로 배포하세요"
else
  echo "  firestore.indexes.json 없음 — skip"
fi

# ── 7. Docker 이미지 빌드 & 푸시 ──────────────────────────
step "7/8" "Docker 이미지 빌드..."
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet
docker build -t "$IMAGE" .
docker push "$IMAGE"
echo "  Image: $IMAGE"

# ── 8. Cloud Run 배포 ─────────────────────────────────────
step "8/8" "Cloud Run 배포..."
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
echo ""
echo "다음 단계:"
echo "1. Secret Manager에서 API 키 및 SMTP 설정"
echo "   gcloud secrets versions add replicate-api-token --data-file=- <<< 'YOUR_TOKEN'"
echo "   gcloud secrets versions add smtp-host --data-file=- <<< 'smtp.gmail.com'"
echo "   gcloud secrets versions add smtp-user --data-file=- <<< 'noreply@liv-ay.com'"
echo "   gcloud secrets versions add smtp-password --data-file=- <<< 'YOUR_APP_PASSWORD'"
echo "2. Firestore Rules 배포"
echo "   firebase deploy --only firestore:rules"
echo "3. Firestore Indexes 배포"
echo "   firebase deploy --only firestore:indexes"

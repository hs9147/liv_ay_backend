#!/bin/bash
# Liv-ay 백엔드 최초 배포 스크립트
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -euo pipefail

# ── 설정 ──────────────────────────────────────────────────
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-backend"
REPO_NAME="liv-ay"
SA_NAME="liv-ay-backend"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
BUCKET_NAME="liv-ay-assets-${PROJECT_ID}"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/backend:latest"

# Cloud Run 런타임 설정 — cloudbuild.yaml(CI 배포)과 반드시 동일하게 유지할 것
# **유휴 비용 0** (총괄 확정 2026-08). 모든 배포 단위가 `min-instances=0`이다 —
# 트래픽이 없을 때 돈이 나가지 않는다. 대가는 콜드 스타트이고, 그건 감수한다.
# 되돌리려면 두 곳을 같이 본다: deploy.sh · cloudbuild.yaml.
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
SELF_MODEL_TOKEN=self-model-token:latest,\
ANDROID_PACKAGE_NAME=android-package-name:latest,\
GOOGLE_PLAY_KEY_JSON=google-play-key-json:latest,\
APPLE_BUNDLE_ID=apple-bundle-id:latest,\
APPLE_API_KEY_ID=apple-api-key-id:latest,\
APPLE_API_ISSUER_ID=apple-api-issuer-id:latest,\
APPLE_API_PRIVATE_KEY=apple-api-private-key:latest,\
KLING_API_KEY=kling-api-key:latest,\
KLING_SECRET_KEY=kling-secret-key:latest,\
ELEVENLABS_API_KEY=elevenlabs-api-key:latest,\
PAYOUT_API_KEY=payout-api-key:latest"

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
  "mail-api-key|REPLACE_ME"
  "mail-template-id-verify|REPLACE_ME"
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

# ── 6-1. Firestore TTL 정책 (expires_at 만료 문서 자동 삭제) ──────────
# idempotency_cache 는 만료(120초) 후에도 애플리케이션 읽기 시점에서만 필터링될 뿐
# DB에서 삭제되지 않아 무한 누적된다. Firestore 네이티브 TTL 정책을 걸어
# expires_at 경과 문서를 자동 삭제한다. (재실행 안전 — 이미 활성화면 no-op)
echo "  Firestore TTL 정책 활성화 (idempotency_cache.expires_at)..."
gcloud firestore fields ttls update expires_at \
  --collection-group=idempotency_cache --enable-ttl --async --quiet 2>/dev/null \
  || echo "  (TTL 설정 실패 — gcloud firestore fields ttls 지원 여부/권한 확인)"
# 동일 패턴 컬렉션(email_verifications 도 expires_at 사용). 필요 시 함께 활성화:
#   gcloud firestore fields ttls update expires_at \
#     --collection-group=email_verifications --enable-ttl --async --quiet

# ── 7. Docker 이미지 빌드 & 푸시 ──────────────────────────
step "7/8" "Docker 이미지 빌드..."
gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet
# Cloud Run은 linux/amd64 이미지를 사용한다. Apple Silicon 등 arm64 로컬 환경에서
# --platform 없이 빌드하면 호스트 아키텍처(arm64)로 빌드되어 배포 이미지가 맞지 않으므로 명시한다.
docker build --platform linux/amd64 -t "$IMAGE" .
docker push "$IMAGE"
echo "  Image: $IMAGE"

# ── 8. Cloud Run 배포 ─────────────────────────────────────
step "8/8" "Cloud Run 배포..."
gcloud run deploy "$SERVICE_NAME" \
  --image="$IMAGE" \
  --region="$REGION" \
  --platform=managed \
  --allow-unauthenticated \
  --min=0 \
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
echo "1. Secret Manager에서 API 키 및 메일 설정"
echo "   gcloud secrets versions add replicate-api-token --data-file=- <<< 'YOUR_TOKEN'"
echo "   gcloud secrets versions add mail-api-key --data-file=- <<< 'YOUR_CHOFAM_MAIL_API_KEY'"
echo "   gcloud secrets versions add mail-template-id-verify --data-file=- <<< 'd-xxxxxxxx'"
echo "2. Firestore Rules 배포"
echo "   firebase deploy --only firestore:rules"
echo "3. Firestore Indexes 배포"
echo "   firebase deploy --only firestore:indexes"

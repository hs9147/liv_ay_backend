#!/bin/bash
# Liv-ay 백엔드 최초 배포 스크립트
# 실행 전: gcloud auth login && gcloud config set project YOUR_PROJECT_ID

set -e  # 오류 시 즉시 중단

PROJECT_ID=$(gcloud config get-value project)
REGION="asia-northeast3"
SERVICE_NAME="liv-ay-backend"
REPO_NAME="liv-ay"

echo "==============================="
echo "Liv-ay 백엔드 배포 시작"
echo "Project: $PROJECT_ID"
echo "Region:  $REGION"
echo "==============================="

# ── 1. API 활성화 ──────────────────────────────────────────
echo "[1/8] API 활성화..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  firestore.googleapis.com \
  secretmanager.googleapis.com \
  storage.googleapis.com \
  aiplatform.googleapis.com \
  --quiet

# ── 2. Artifact Registry 저장소 생성 ──────────────────────
echo "[2/8] Artifact Registry 생성..."
gcloud artifacts repositories create $REPO_NAME \
  --repository-format=docker \
  --location=$REGION \
  --description="Liv-ay Docker images" \
  --quiet 2>/dev/null || echo "  (이미 존재)"

# ── 3. 서비스 계정 생성 ────────────────────────────────────
echo "[3/8] 서비스 계정 생성..."
SA_NAME="liv-ay-backend"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud iam service-accounts create $SA_NAME \
  --display-name="Liv-ay Backend Service Account" \
  --quiet 2>/dev/null || echo "  (이미 존재)"

# 필요한 IAM 권한 부여
for ROLE in \
  "roles/datastore.user" \
  "roles/storage.objectAdmin" \
  "roles/secretmanager.secretAccessor" \
  "roles/aiplatform.user" \
  "roles/logging.logWriter"; do
  gcloud projects add-iam-policy-binding $PROJECT_ID \
    --member="serviceAccount:$SA_EMAIL" \
    --role="$ROLE" \
    --quiet
done
echo "  서비스 계정 권한 설정 완료"

# ── 4. Secret Manager 시크릿 생성 ─────────────────────────
echo "[4/8] Secret Manager 시크릿 초기화..."

create_secret_if_not_exists() {
  local SECRET_NAME=$1
  local SECRET_VALUE=$2
  if ! gcloud secrets describe $SECRET_NAME --quiet 2>/dev/null; then
    echo -n "$SECRET_VALUE" | gcloud secrets create $SECRET_NAME \
      --data-file=- \
      --quiet
    echo "  Created: $SECRET_NAME"
  else
    echo "  Exists: $SECRET_NAME (skip)"
  fi
}

create_secret_if_not_exists "liv-ay-project-id"        "$PROJECT_ID"
create_secret_if_not_exists "liv-ay-gcs-bucket"        "liv-ay-assets-${PROJECT_ID}"
create_secret_if_not_exists "replicate-api-token"      "REPLACE_ME"
create_secret_if_not_exists "fal-api-key"              "REPLACE_ME"
create_secret_if_not_exists "smtp-host"                "REPLACE_ME"
create_secret_if_not_exists "smtp-user"                "REPLACE_ME"
create_secret_if_not_exists "smtp-password"            "REPLACE_ME"

echo "  ⚠️  Secret Manager에서 REPLACE_ME 값을 실제 API 키로 교체하세요"

# ── 5. Cloud Storage 버킷 생성 ────────────────────────────
echo "[5/8] Cloud Storage 버킷 생성..."
BUCKET_NAME="liv-ay-assets-${PROJECT_ID}"
gsutil mb -p $PROJECT_ID -c STANDARD -l $REGION gs://$BUCKET_NAME 2>/dev/null || echo "  (이미 존재)"
gsutil iam ch allUsers:objectViewer gs://$BUCKET_NAME
echo "  Bucket: gs://$BUCKET_NAME"

# ── 6. Firestore 인덱스 배포 ──────────────────────────────
echo "[6/8] Firestore 인덱스 배포..."
if [ -f "firestore.indexes.json" ]; then
  # JSON 주석 제거 후 배포 (주석 포함 JSON은 firebase CLI 필요)
  echo "  firebase deploy --only firestore:indexes 로 배포하세요"
else
  echo "  firestore.indexes.json 없음 — skip"
fi

# ── 7. Docker 이미지 빌드 & 푸시 ──────────────────────────
echo "[7/8] Docker 이미지 빌드..."
IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO_NAME/backend:latest"

gcloud auth configure-docker $REGION-docker.pkg.dev --quiet
docker build -t $IMAGE .
docker push $IMAGE
echo "  Image: $IMAGE"

# ── 8. Cloud Run 배포 ─────────────────────────────────────
echo "[8/8] Cloud Run 배포..."
gcloud run deploy $SERVICE_NAME \
  --image=$IMAGE \
  --region=$REGION \
  --platform=managed \
  --allow-unauthenticated \
  --min-instances=1 \
  --max-instances=10 \
  --memory=512Mi \
  --cpu=1 \
  --timeout=60s \
  --concurrency=80 \
  --set-env-vars="APP_ENV=production,GCP_REGION=$REGION" \
  --set-secrets="GCP_PROJECT_ID=liv-ay-project-id:latest,GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest,REPLICATE_API_TOKEN=replicate-api-token:latest,FAL_API_KEY=fal-api-key:latest,SMTP_HOST=smtp-host:latest,SMTP_USER=smtp-user:latest,SMTP_PASSWORD=smtp-password:latest" \
  --service-account=$SA_EMAIL \
  --quiet

SERVICE_URL=$(gcloud run services describe $SERVICE_NAME \
  --region=$REGION --format='value(status.url)')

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

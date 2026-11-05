#!/bin/bash
# 비공개 렌더 worker와 durable queue를 준비한다. 기존 media-api 활성화는 마지막 단계다.
set -euo pipefail
PROJECT_ID="$(gcloud config get-value project)"
REGION="us-central1"
SERVICE_NAME="liv-ay-model3d-worker"
SA_NAME="liv-ay-backend"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
QUEUE_NAME="liv-ay-model3d"
MIN_INSTANCES=0
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/liv-ay/model3d-worker:latest"

gcloud services enable cloudtasks.googleapis.com --project "${PROJECT_ID}"
gcloud builds submit --region="${REGION}" --project "${PROJECT_ID}" \
  --config cloudbuild.model3d.yaml --substitutions="_IMAGE=${IMAGE}" .
gcloud run deploy "${SERVICE_NAME}" --image "${IMAGE}" --project "${PROJECT_ID}" \
  --region "${REGION}" --service-account "${SA_EMAIL}" --min=0 --min-instances "${MIN_INSTANCES}" --max-instances 2 \
  --cpu 4 --memory 8Gi --concurrency 1 --timeout 900s --execution-environment gen2 \
  --env-vars-file env.production.yaml \
  --set-secrets "GCP_PROJECT_ID=liv-ay-project-id:latest,GCS_BUCKET_NAME=liv-ay-gcs-bucket:latest,FAL_API_KEY=fal-api-key:latest" \
  --add-custom-audiences liv-ay-internal --no-allow-unauthenticated
gcloud run services add-iam-policy-binding "${SERVICE_NAME}" --project "${PROJECT_ID}" \
  --region "${REGION}" --member "serviceAccount:${SA_EMAIL}" --role roles/run.invoker

if ! gcloud tasks queues describe "${QUEUE_NAME}" --location "${REGION}" --project "${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud tasks queues create "${QUEUE_NAME}" --location "${REGION}" --project "${PROJECT_ID}"
fi
gcloud tasks queues update "${QUEUE_NAME}" --location "${REGION}" --project "${PROJECT_ID}" \
  --max-concurrent-dispatches 2 --max-dispatches-per-second 1 \
  --max-attempts 20 --min-backoff 30s --max-backoff 600s --max-retry-duration 86400s
gcloud tasks queues add-iam-policy-binding "${QUEUE_NAME}" --location "${REGION}" --project "${PROJECT_ID}" \
  --member "serviceAccount:${SA_EMAIL}" --role roles/cloudtasks.enqueuer
gcloud iam service-accounts add-iam-policy-binding "${SA_EMAIL}" --project "${PROJECT_ID}" \
  --member "serviceAccount:${SA_EMAIL}" --role roles/iam.serviceAccountUser

WORKER_URL="$(gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --project "${PROJECT_ID}" --format='value(status.url)')"
echo "worker: ${WORKER_URL}"
echo "검증 후 env.production.yaml에 MODEL3D_WORKER_URL 및 MODEL3D_ENABLED/MODEL3D_REFERENCES_ENABLED를 설정하고 ./deploy-media.sh를 실행합니다."

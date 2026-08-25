#!/bin/bash
# 버킷 CORS 적용 — **웹에서 이미지 바이트를 읽으려면 이게 있어야 한다.**
#
# 나가는 이미지에는 AI 표식을 새긴다(총괄 확정 2026-08). 앱에서는 내려받은 파일을
# 기기에서 새기는데, 웹에서는 브라우저가 그림 바이트를 먼저 읽어야 하고 그 읽기가
# CORS에 걸린다. 설정이 없으면 새길 수가 없어서 **표식 없는 파일이 나가거나
# 다운로드가 실패한다.** 미리보기도 같은 읽기를 탄다.
#
# 실행 순서가 중요하다: **이걸 먼저 적용하고 웹을 배포한다.** 반대로 하면 그
# 사이에 웹 다운로드가 실패한다(표식 없는 파일이 나가는 것보다는 낫지만,
# 순서를 지키면 둘 다 없다).
#
# **Studio 웹은 읽기만 하지 않는다** — 웹툰 페이지를 서명 URL로 PUT한다(universe
# 업로드 스키마 v1 §2). 그래서 studio 오리진에 PUT이 열려 있어야 하고, 없으면
# 브라우저가 preflight에서 끊어 **업로드가 시작조차 못 한다.**
#
# 어느 버킷인가 — 틀리기 쉽다. studio-api가 쓰는 것은 `GCS_BUCKET_NAME`이 가리키는
# 버킷이고 운영에서는 `liv-ay-assets-liv-ay`다. Firebase 기본 버킷
# (`liv-ay.firebasestorage.app`)과 **다르다.** 엉뚱한 쪽에 적용하면 설정은 있는데
# 고쳐지는 것이 없다.
#
# 인증은 ADC다 — 키 파일을 쓰지 않는다.
#   gcloud auth login && gcloud config set project YOUR_PROJECT_ID
#
# 확인:
#   gcloud storage buckets describe gs://BUCKET --format='value(cors_config)'
set -euo pipefail

BUCKET="${1:-}"
if [ -z "${BUCKET}" ]; then
  echo "사용법: ./apply-cors.sh <버킷 이름>   (gs:// 없이)" >&2
  echo "예:    ./apply-cors.sh liv-ay.firebasestorage.app" >&2
  exit 1
fi

echo "[1] 현재 설정"
gcloud storage buckets describe "gs://${BUCKET}" --format='value(cors_config)' || true

echo
echo "[2] cors.json 적용"
gcloud storage buckets update "gs://${BUCKET}" --cors-file=cors.json

echo
echo "[3] 적용 후"
gcloud storage buckets describe "gs://${BUCKET}" --format='value(cors_config)'

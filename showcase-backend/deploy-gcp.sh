#!/usr/bin/env bash
# deploy-gcp.sh — Deploy Python-Apps-Collection showcase gateway to GCP Cloud Run (us-central1 Free Tier).
#
# Usage:
#   GCP_PROJECT_ID=your-gemini-project ./showcase-backend/deploy-gcp.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PROJECT_ID="${GCP_PROJECT_ID:-${PROJECT_ID:-}}"
REGION="${GCP_REGION:-us-central1}"
SERVICE="${CLOUD_RUN_SERVICE:-python-apps-showcase}"
AR_REPO="${AR_REPO:-showcase-apps}"
ALLOWED_ORIGINS="${ALLOWED_ORIGINS:-https://allen5288.github.io}"

if [ -z "$PROJECT_ID" ]; then
  echo "Error: GCP_PROJECT_ID is required. Example: GCP_PROJECT_ID=my-gemini-project $0" >&2
  exit 1
fi

IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$AR_REPO/$SERVICE:latest"

echo "==> Enabling Cloud Run, Cloud Build & Artifact Registry APIs..."
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com --project "$PROJECT_ID"

if ! gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud artifacts repositories create "$AR_REPO" --repository-format=docker --location="$REGION" --project "$PROJECT_ID"
fi

TMP_CFG=$(mktemp)
trap 'rm -f "$TMP_CFG"' EXIT
cat > "$TMP_CFG" <<EOF
steps:
  - name: 'gcr.io/cloud-builders/docker'
    args: ['build', '-f', 'showcase-backend/Dockerfile', '-t', '$IMAGE', '.']
images: ['$IMAGE']
EOF

gcloud builds submit "$REPO_ROOT" --config "$TMP_CFG" --project "$PROJECT_ID"

gcloud run deploy "$SERVICE" \
  --image "$IMAGE" \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --platform managed \
  --allow-unauthenticated \
  --min-instances 0 \
  --max-instances 2 \
  --memory 512Mi \
  --cpu 1 \
  --set-env-vars "ALLOWED_ORIGINS=$ALLOWED_ORIGINS"

URL=$(gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROJECT_ID" --format="value(status.url)")
echo ""
echo "==================================================================="
echo "Python Showcase Deployed: $URL"
echo "Test health: curl $URL/health"
echo "Preview showcase: https://allen5288.github.io/Python-Apps-Collection/?api=$URL"
echo "==================================================================="

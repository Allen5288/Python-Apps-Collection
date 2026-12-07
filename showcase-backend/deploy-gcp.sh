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
SHOWCASE_SA_NAME="${SHOWCASE_SA_NAME:-sa-showcase-runner}"
RUNTIME_SA="${CLOUD_RUN_SA:-$SHOWCASE_SA_NAME@$PROJECT_ID.iam.gserviceaccount.com}"
SKIP_BOOTSTRAP="${SKIP_BOOTSTRAP:-0}"
BUILD_MODE="${BUILD_MODE:-cloudbuild}"
GIT_SHA="${GIT_SHA:-$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo latest)}"

if [ -z "$PROJECT_ID" ]; then
  echo "Error: GCP_PROJECT_ID is required. Example: GCP_PROJECT_ID=my-gemini-project $0" >&2
  exit 1
fi

IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$AR_REPO/$SERVICE:$GIT_SHA"

SA_FLAG=()
if [ "$SKIP_BOOTSTRAP" != "1" ]; then
  echo "==> Enabling Cloud Run, Cloud Build, Artifact Registry & IAM APIs..."
  gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com iam.googleapis.com --project "$PROJECT_ID"

  if ! gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
    gcloud artifacts repositories create "$AR_REPO" --repository-format=docker --location="$REGION" --project "$PROJECT_ID"
  fi

  if [ -z "${CLOUD_RUN_SA:-}" ]; then
    if ! gcloud iam service-accounts describe "$RUNTIME_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
      gcloud iam service-accounts create "$SHOWCASE_SA_NAME" \
        --display-name="Zero-Privilege Showcase Cloud Run Runtime" \
        --project "$PROJECT_ID" || true
    fi
    if gcloud iam service-accounts describe "$RUNTIME_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
      SA_FLAG=(--service-account "$RUNTIME_SA")
    fi
  else
    SA_FLAG=(--service-account "$RUNTIME_SA")
  fi
else
  SA_FLAG=(--service-account "$RUNTIME_SA")
fi

if [ "$BUILD_MODE" = "docker" ]; then
  echo "==> Building & pushing image with Docker ($IMAGE)..."
  gcloud auth print-access-token | docker login -u oauth2accesstoken --password-stdin "https://$REGION-docker.pkg.dev"
  docker build --platform linux/amd64 -f "$REPO_ROOT/showcase-backend/Dockerfile" -t "$IMAGE" "$REPO_ROOT"
  docker push "$IMAGE"
else
  echo "==> Building image with Cloud Build ($IMAGE)..."
  TMP_CFG=$(mktemp)
  trap 'rm -f "$TMP_CFG"' EXIT
  cat > "$TMP_CFG" <<EOF
steps:
  - name: 'gcr.io/cloud-builders/docker'
    args: ['build', '-f', 'showcase-backend/Dockerfile', '-t', '$IMAGE', '.']
images: ['$IMAGE']
EOF

  gcloud builds submit "$REPO_ROOT" --config "$TMP_CFG" --project "$PROJECT_ID"
fi

gcloud run deploy "$SERVICE" \
  --quiet \
  --image "$IMAGE" \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --platform managed \
  --allow-unauthenticated \
  --min-instances 0 \
  --max-instances 1 \
  --memory 512Mi \
  --cpu 1 \
  --concurrency 40 \
  --timeout 15s \
  ${SA_FLAG[@]+"${SA_FLAG[@]}"} \
  --set-env-vars "ALLOWED_ORIGINS=$ALLOWED_ORIGINS,RATE_LIMIT_PER_IP_MAX=60,WRITE_RATE_LIMIT_MAX=20,RATE_LIMIT_GLOBAL_MAX=240"

URL=$(gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROJECT_ID" --format="value(status.url)")
echo ""
echo "==================================================================="
echo "Python Showcase Deployed: $URL"
echo "Test health: curl $URL/health"
echo "Preview showcase: https://allen5288.github.io/Python-Apps-Collection/?api=$URL"
echo "==================================================================="

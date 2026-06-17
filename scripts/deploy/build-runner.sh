#!/bin/bash
set -e

PROJECT_ID="assetrx-slr"
SHA=$(git rev-parse --short HEAD)
IMAGE="us-east1-docker.pkg.dev/${PROJECT_ID}/griidai-docker/griidai-runner:${SHA}"
SA="projects/${PROJECT_ID}/serviceAccounts/griidai-backend-sa@${PROJECT_ID}.iam.gserviceaccount.com"

echo "🏗️  Building and Pushing Runner image using cloudbuild.yaml..."
echo "📦 Target Image: $IMAGE"

gcloud beta builds submit \
    --config cloudbuild.yaml \
    --project "$PROJECT_ID" \
    --service-account="$SA" \
    --substitutions=SHORT_SHA="$SHA",_ENV="latest" \
    --quiet

echo "✅ Build Complete. Image SHA: $SHA"
echo "To deploy this image, run: ./scripts/deploy/deploy-tiers.sh development $SHA"

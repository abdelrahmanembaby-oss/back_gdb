#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE_TAG="pmtiles-toolchain:latest"

docker build -f "$ROOT_DIR/pipeline/Dockerfile.toolchain" -t "$IMAGE_TAG" "$ROOT_DIR/pipeline"

docker run --rm \
  -v "$ROOT_DIR":"/workspace" \
  -w /workspace \
  "$IMAGE_TAG" \
  bash /workspace/pipeline/build_pmtiles.sh "$@"

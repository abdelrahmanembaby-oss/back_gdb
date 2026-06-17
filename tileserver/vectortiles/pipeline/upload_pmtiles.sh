#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <local.pmtiles> <gs://bucket/path/file.pmtiles>"
  exit 1
fi

INPUT="$1"
DEST="$2"

if [[ ! -f "$INPUT" ]]; then
  echo "Input file not found: $INPUT"
  exit 1
fi

if [[ "$DEST" != gs://* ]]; then
  echo "Destination must start with gs://"
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud is required"
  exit 1
fi

gcloud storage cp "$INPUT" "$DEST"
gcloud storage objects update "$DEST" --cache-control="public,max-age=3600"

echo "Uploaded: $DEST"

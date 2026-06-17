#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${1:-${SCRIPT_DIR}/.venv}"

python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/python" -m pip install --upgrade pip setuptools wheel

echo "Virtual environment created at: ${VENV_DIR}"
echo
echo "Activate it with:"
echo "  source ${VENV_DIR}/bin/activate"
echo
echo "This cost tool currently uses only Python standard-library modules plus the local gcloud CLI."
echo "No additional pip packages are required today."

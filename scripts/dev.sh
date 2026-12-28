#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export AURETONE_DATA_DIR="${AURETONE_DATA_DIR:-./data}"
export AURETONE_MUSIC_DIR="${AURETONE_MUSIC_DIR:-./music}"
PORT="${AURETONE_PORT:-8780}"
echo "Starting Auretone locally at http://127.0.0.1:${PORT}/"
exec .venv/bin/uvicorn backend.app:create_app --factory --host 127.0.0.1 --port "${PORT}"

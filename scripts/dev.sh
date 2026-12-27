#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export SONORA_DATA_DIR="${SONORA_DATA_DIR:-./data}"
export SONORA_MUSIC_DIR="${SONORA_MUSIC_DIR:-./music}"
PORT="${SONORA_PORT:-8780}"
echo "Starting Sonora locally at http://127.0.0.1:${PORT}/"
exec .venv/bin/uvicorn backend.app:create_app --factory --host 127.0.0.1 --port "${PORT}"

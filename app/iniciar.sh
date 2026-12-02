#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PORT="${PORT:-8000}"

cd "$PROJECT_DIR"
"$PROJECT_DIR/venv/bin/python" -m app.backend.worker &
WORKER_PID=$!
trap 'kill "$WORKER_PID" 2>/dev/null || true' EXIT INT TERM

"$PROJECT_DIR/venv/bin/uvicorn" backend.api:app \
  --app-dir "$SCRIPT_DIR" \
  --host 127.0.0.1 \
  --port "$PORT"

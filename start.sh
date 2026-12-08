#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
BACKEND_PORT="${BACKEND_PORT:-8765}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
HEADLESS=0
CHAT_MODE=0
CLI_ARGS=()
for arg in "$@"; do
  if [ "$arg" = "--headless" ]; then
    HEADLESS=1
  elif [ "$arg" = "--chat" ]; then
    HEADLESS=1
    CHAT_MODE=1
  else
    CLI_ARGS+=("$arg")
  fi
done

# Load .env if present (never committed to Git)
if [ -f "$ROOT_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
fi

echo "[Signal-First CRMbot] Workspace: $ROOT_DIR"

# Ensure Python venv exists
if [ ! -x "$BACKEND_DIR/.venv/bin/uvicorn" ]; then
  echo "[Setup] Creating Python virtualenv and installing backend dependencies..."
  python3 -m venv "$BACKEND_DIR/.venv"
  "$BACKEND_DIR/.venv/bin/pip" install -q -r "$BACKEND_DIR/requirements.txt"
fi

# Ensure frontend node_modules exists (only in full mode)
if [ "$HEADLESS" -eq 0 ] && [ ! -d "$FRONTEND_DIR/node_modules" ]; then
  echo "[Setup] Installing frontend dependencies..."
  (cd "$FRONTEND_DIR" && npm install)
fi

PIDS=()
cleanup() {
  echo ""
  echo "[Signal-First CRMbot] Stopping services..."
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT INT TERM

echo "[Backend] Starting FastAPI on http://127.0.0.1:${BACKEND_PORT}"
(
  cd "$BACKEND_DIR"
  exec "$BACKEND_DIR/.venv/bin/uvicorn" app.main:app --host 127.0.0.1 --port "$BACKEND_PORT"
) &
PIDS+=($!)

# Wait briefly for backend health
for _ in $(seq 1 20); do
  if curl -fsS "http://127.0.0.1:${BACKEND_PORT}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.3
done

if [ "$CHAT_MODE" -eq 1 ]; then
  cd "$BACKEND_DIR"
  "$BACKEND_DIR/.venv/bin/python" -m app.cli --url "http://127.0.0.1:${BACKEND_PORT}" "${CLI_ARGS[@]}"
  exit 0
fi

if [ "$HEADLESS" -eq 0 ]; then
  echo "[Frontend] Starting Vite UI on http://localhost:${FRONTEND_PORT}"
  (
    cd "$FRONTEND_DIR"
    exec npm run dev -- --port "$FRONTEND_PORT"
  ) &
  PIDS+=($!)
fi

echo ""
echo "========================================================"
echo "  Signal-First CRMbot is running!"
if [ "$HEADLESS" -eq 0 ]; then
  echo "  UI Console : http://localhost:${FRONTEND_PORT}"
else
  echo "  Mode       : Headless Beeper-Native Multi-Bot"
fi
echo "  CLI Chat   : ./chat.sh"
echo "  API Docs   : http://127.0.0.1:${BACKEND_PORT}/docs"
echo "  Press Ctrl+C to stop."
echo "========================================================"

wait

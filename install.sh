#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"

echo "=== Signal-First CRMbot Installer ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (>=3.10) is required." >&2
  exit 1
fi

if [ ! -f "$ROOT_DIR/.env" ]; then
  cp "$ROOT_DIR/.env.example" "$ROOT_DIR/.env"
  echo "[1/3] Created .env from .env.example — edit .env to add AGENT_01_API_KEY (or DEEPSEEK_API_KEY)."
else
  echo "[1/3] Found existing .env (kept untouched)."
fi

echo "[2/3] Setting up Python virtual environment..."
if [ ! -d "$BACKEND_DIR/.venv" ]; then
  python3 -m venv "$BACKEND_DIR/.venv"
fi
"$BACKEND_DIR/.venv/bin/pip" install -q --upgrade pip
"$BACKEND_DIR/.venv/bin/pip" install -q -r "$BACKEND_DIR/requirements.txt"

chmod +x "$ROOT_DIR/start.sh" "$ROOT_DIR/chat.sh" "$ROOT_DIR/install.sh" 2>/dev/null || true

echo "[3/3] Verifying installation with pytest..."
(cd "$BACKEND_DIR" && PYTHONPATH=. .venv/bin/pytest -q)

echo ""
echo "Install complete!"
echo "  Headless Beeper mode : ./start.sh --headless"
echo "  Interactive CLI chat : ./chat.sh  (or ./start.sh --chat)"
echo "  Full mode (with UI)  : ./start.sh"

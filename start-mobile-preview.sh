#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "$0")" && pwd)"
port="${CRMBOT_MOBILE_PORT:-8766}"
bind="${CRMBOT_MOBILE_HOST:-0.0.0.0}"
sandbox_dir="$(mktemp -d "${TMPDIR:-/tmp}/crmbot-mobile.XXXXXX")"

cd "$root/frontend"
if [[ ! -d node_modules ]]; then
  npm ci
fi
npm run build

cd "$root/backend"
exec env -i PATH="$PATH" PYTHON_DOTENV_DISABLED=1 CRMBOT_DB_PATH="$sandbox_dir/crmbot.db" \
  "$root/backend/.venv/bin/python" -m uvicorn app.mobile_preview:app --host "$bind" --port "$port"

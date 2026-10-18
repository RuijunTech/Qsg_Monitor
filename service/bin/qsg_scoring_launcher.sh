#!/usr/bin/env bash
# 同父启动 supervisor + FastAPI（supervisor 带 ppid 看门狗，必须与 FastAPI 同父）。
# 用法：service/bin/qsg_scoring_launcher.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -z "${QSG_SUPERVISOR_TOKEN:-}" ]]; then
  QSG_SUPERVISOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  export QSG_SUPERVISOR_TOKEN
fi

PORT="${PORT:-8000}"
SUPERVISOR_PORT="${QSG_SUPERVISOR_PORT:-8765}"
export QSG_SUPERVISOR_URL="${QSG_SUPERVISOR_URL:-http://127.0.0.1:${SUPERVISOR_PORT}}"

python -m app.supervisor --port "$SUPERVISOR_PORT" &
SUPERVISOR_PID=$!
trap 'kill "$SUPERVISOR_PID" 2>/dev/null || true' INT TERM

# exec 让 uvicorn 继承本 shell 的 pid：supervisor 的父进程即 FastAPI 进程。
exec python -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT"

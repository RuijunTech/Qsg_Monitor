#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# start-main.sh  ·  启动 main 环境（后端 :8010  前端 :3000）
# 用法：bash scripts/start-main.sh
# ─────────────────────────────────────────────────────────────────
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="/nas/qsg_monitor/logs"

# ── 后端 ──────────────────────────────────────────────────────────
echo "▶ 启动后端 main (port 8010) ..."
cd "$REPO_ROOT/service"

set -a; source .env.main; set +a

if [[ -f ".venv/bin/uvicorn" ]]; then
    UVICORN=".venv/bin/uvicorn"
else
    UVICORN="uvicorn"
fi

$UVICORN app.main:app --host 0.0.0.0 --port "${PORT:-8010}" \
    >> "$LOG_DIR/backend-main.log" 2>&1 &
BACKEND_PID=$!
echo "  后端 PID=$BACKEND_PID  http://localhost:${PORT:-8010}"

# ── 前端 ──────────────────────────────────────────────────────────
echo "▶ 构建并启动前端 main (port 3000) ..."
cd "$REPO_ROOT/frontend"
# NEXT_PUBLIC_API_BASE 必须在 build 时注入（对外走外网 IP）
NEXT_PUBLIC_API_BASE="http://39.101.1.234:8010" npm run build
PORT=3000 npm start >> "$LOG_DIR/frontend-main.log" 2>&1 &
FRONTEND_PID=$!
echo "  前端 PID=$FRONTEND_PID  http://localhost:3000"

# ── 等待 & 清理 ───────────────────────────────────────────────────
echo ""
echo "main 环境已启动。按 Ctrl-C 停止所有进程。"
echo "  后端 API : http://39.101.1.234:8010"
echo "  前端页面 : http://39.101.1.234:3000"
trap "echo '正在停止...'; kill $BACKEND_PID $FRONTEND_PID 2>/dev/null; echo '已停止'" INT TERM
wait

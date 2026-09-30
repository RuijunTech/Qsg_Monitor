#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# start-dev.sh  ·  启动 dev 环境（后端 :7001  前端 :7000）
# 用法：bash scripts/start-dev.sh
# ─────────────────────────────────────────────────────────────────
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="${QSG_LOG_DIR:-$REPO_ROOT/logs}"
mkdir -p "$LOG_DIR"

# ── 后端 ──────────────────────────────────────────────────────────
echo "▶ 启动后端 dev (port 7001) ..."
cd "$REPO_ROOT/service"

# 加载 dev 环境变量
set -a; source .env.dev; set +a

if [[ -f ".venv/bin/uvicorn" ]]; then
    UVICORN=".venv/bin/uvicorn"
else
    UVICORN="uvicorn"
fi

$UVICORN app.main:app --host 0.0.0.0 --port "${PORT:-7001}" --reload \
    >> "$LOG_DIR/backend-dev.log" 2>&1 &
BACKEND_PID=$!
echo "  后端 PID=$BACKEND_PID  http://localhost:${PORT:-7001}"

# ── 前端 ──────────────────────────────────────────────────────────
echo "▶ 启动前端 dev (port 7000) ..."
cd "$REPO_ROOT/frontend"
# NEXT_PUBLIC_API_BASE 在运行时由 authClient.ts 读取（dev server 模式支持运行时注入）
NEXT_PUBLIC_API_BASE="http://39.101.1.234:7001" npm run dev -- --port 7000 \
    >> "$LOG_DIR/frontend-dev.log" 2>&1 &
FRONTEND_PID=$!
echo "  前端 PID=$FRONTEND_PID  http://localhost:7000"

# ── 等待 & 清理 ───────────────────────────────────────────────────
echo ""
echo "dev 环境已启动。按 Ctrl-C 停止所有进程。"
echo "  后端 API : http://localhost:7001"
echo "  前端页面 : http://localhost:7000"
trap "echo '正在停止...'; kill $BACKEND_PID $FRONTEND_PID 2>/dev/null; echo '已停止'" INT TERM
wait

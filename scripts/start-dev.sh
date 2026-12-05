#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# start-dev.sh  ·  启动 dev 环境（后端 :7001  前端 :7000）
# 用法：bash scripts/start-dev.sh
# ─────────────────────────────────────────────────────────────────
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="${QSG_LOG_DIR:-$REPO_ROOT/logs}"
mkdir -p "$LOG_DIR"

# 清 /dev/shm 里上次退出残留的段（tmpfs = 内存，且 512MB/次重启地累积）。
# 只删「无进程持有且 PID 已死」的，运行中/别家的段一律跳过。退出码恒 0。
bash "$REPO_ROOT/scripts/cleanup-shm-segments.sh" --quiet >> "$LOG_DIR/shm-clean.log" 2>&1 || true

# ── 后端 ──────────────────────────────────────────────────────────
echo "▶ 启动后端 dev (port 7001) ..."
cd "$REPO_ROOT/service"

# 加载 dev 环境变量
set -a; source .env.dev; set +a

if [[ -f ".venv/bin/uvicorn" ]]; then
    UVICORN=".venv/bin/uvicorn"
    PYTHON=".venv/bin/python"
else
    UVICORN="uvicorn"
    PYTHON="python"
fi

# --reload-dir app：只监视 app/ 下的 .py。默认监视整个 service/（含 tests/、
# .venv/）——改测试/装依赖也会触发 reload，而每次 reload 都会连带重启因子链路
# （qsg-signal-live + market-ingest），代价是「全天重放」≈100 分钟（今天实测：盘中
# 改 4 次代码 → 4 次重放，得分滞后 3~4 小时）。
$UVICORN app.main:app --host 0.0.0.0 --port "${PORT:-7001}" --reload --reload-dir app \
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

# ── 多模型打分 Runner ─────────────────────────────────────────────
# 独立进程（docs/plan_20260907.md 的 Runner）：读因子段 → 写分数段 v2 →
# 后端 MultiConsumer 消费进 model_score_latest。缺少它时看板的
# 「得分值 / 封板概率 / 撤单因子」三列会全空（不会报错，只会静默空白）。
# 不放在 uvicorn 进程里：它不跟随 --reload 重启，避免盘中反复重建分数段。
echo "▶ 启动多模型打分 Runner ..."
cd "$REPO_ROOT/service"
# 用锚定正则匹配真正在跑的 python 进程：直接 pgrep -f "app.runner.multi_main"
# 会误伤任何命令行里带这段字样的 shell（例如外部用一条 bash -c 拉起本脚本时），
# 结果是 Runner 被「已有实例」跳过、根本没启动，看板得分列静默空白。
RUNNER_PAT='^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$'
if pgrep -f "$RUNNER_PAT" >/dev/null 2>&1; then
    # 单实例：两个 Runner 会同时往同一分数段追加，帧序号互相打架
    RUNNER_PID=""
    echo "  已有 Runner 在跑（$(pgrep -f "$RUNNER_PAT" | tr '\n' ' ')），跳过"
else
    # QSG_MODELS_ROOT 默认值 "service/models" 是相对 cwd 的，这里显式给绝对路径
    QSG_MODELS_ROOT="${QSG_MODELS_ROOT:-$REPO_ROOT/service/models}" \
        "$PYTHON" -m app.runner.multi_main \
        >> "$LOG_DIR/multi-runner.log" 2>&1 &
    RUNNER_PID=$!
    echo "  Runner PID=$RUNNER_PID  segment=/dev/shm/${QSG_SCORES_V2:-qsg_scores_v2}"
fi

# ── 等待 & 清理 ───────────────────────────────────────────────────
echo ""
echo "dev 环境已启动。按 Ctrl-C 停止所有进程。"
echo "  后端 API : http://localhost:7001"
echo "  前端页面 : http://localhost:7000"
trap "echo '正在停止...'; kill $BACKEND_PID $FRONTEND_PID ${RUNNER_PID:-} 2>/dev/null; echo '已停止'" INT TERM
wait

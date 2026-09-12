#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# redeploy-main.sh · 将 dev 合并进 main 并重启常驻服务
# 在 main worktree 目录运行：bash scripts/redeploy-main.sh
#
# 流程：
#   1. dev worktree 提交检查（有未提交改动则中止）
#   2. main worktree fast-forward 到最新 dev（仅允许 ff，避免分叉）
#   3. 后端依赖同步 + 前端 production build
#   4. systemctl --user 重启后端/前端服务
# ─────────────────────────────────────────────────────────────────
set -euo pipefail

MAIN_DIR="/home/huajun/ai_projects/Qsg_Monitor-main"
DEV_DIR="/home/huajun/ai_projects/Qsg_Monitor"
API_BASE="http://39.101.1.234:8010"

echo "▶ [1/4] 检查 dev 工作区是否干净 ..."
if [[ -n "$(git -C "$DEV_DIR" status --porcelain)" ]]; then
    echo "✗ dev 工作区有未提交改动，请先提交或 stash：" >&2
    git -C "$DEV_DIR" status -s >&2
    exit 1
fi

echo "▶ [2/4] main fast-forward 到 dev ..."
# main worktree 可能带有仅存在于 main 的端口配置提交；先确认 dev 是 main 的后代
if git -C "$MAIN_DIR" merge-base --is-ancestor main dev; then
    git -C "$MAIN_DIR" merge dev --ff-only
else
    echo "✗ main 与 dev 已分叉（main 有 dev 缺失的提交），无法 ff-only 合并。" >&2
    echo "  请手动处理：git -C $MAIN_DIR log --oneline dev..main" >&2
    exit 1
fi

echo "▶ [3/4] 同步依赖并构建前端 ..."
cd "$MAIN_DIR/service"
.venv/bin/pip install -q -e . >/dev/null
cd "$MAIN_DIR/frontend"
npm install --no-audit --no-fund >/dev/null 2>&1
NEXT_PUBLIC_API_BASE="$API_BASE" npm run build

echo "▶ [4/4] 重启常驻服务 ..."
# 非登录 shell 下直接 systemctl --user 总线不可达，统一用 --machine 连接
SCTL=(systemctl --user --machine=huajun@.host)
"${SCTL[@]}" restart qsg-main-backend.service
"${SCTL[@]}" restart qsg-main-frontend.service

echo ""
echo "✓ 重新部署完成。"
"${SCTL[@]}" --no-pager status qsg-main-backend.service qsg-main-frontend.service | grep -E "Active:|Main PID:" || true
echo "  后端 API : $API_BASE"
echo "  前端页面 : http://39.101.1.234:3000"

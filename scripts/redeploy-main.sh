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

echo "▶ [2/4] 将 dev 合并进 main ..."
# main 带有仅属于 main 的部署提交（端口/systemd/脚本），与 dev 天然分叉，
# 所以用常规合并而非 ff-only。冲突时中止，保护正在对外的 main。
if ! git -C "$MAIN_DIR" merge dev --no-edit -m "chore(main): merge dev for redeploy"; then
    echo "✗ dev→main 合并冲突，已中止。main 服务保持旧版不受影响。" >&2
    git -C "$MAIN_DIR" merge --abort 2>/dev/null || true
    echo "  请手动解冲突：git -C $MAIN_DIR merge dev" >&2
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

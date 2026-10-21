#!/usr/bin/env bash
# setup_close_watcher.sh - 安装盘后日终打分 watcher 的 systemd --user 单元（issue #58）
#
# 用法: ./scripts/setup_close_watcher.sh [main|dev]   # 默认 main
#
# 单元行为:
#   - 常驻轮询（5s）：实时快照段最新 tick >= 15:00 且墙钟 >= 15:05 时拉起
#     app.runner.close_main；15:40 覆盖一轮；rc∈{2,3} 每 10 分钟重试至 16:00
#   - 重启允许再触发（任务幂等）；回滚 = systemctl --user stop qsg-<env>-close-watcher
#
# 环境变量透传（与 close_main 默认一致，通常无需覆盖）:
#   IMMUTABLE_DB / QSG_CLOSE_FACTOR_DIR / QSG_CLOSE_TICK_TIME / QSG_CLOSE_GRACE_MS ...

set -euo pipefail

ENV_NAME="${1:-main}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
SERVICE_DIR="$REPO_ROOT/service"
VENV_PY="$SERVICE_DIR/.venv/bin/python"

if [[ ! -x "$VENV_PY" ]]; then
    echo "错误: 未找到服务 venv python: $VENV_PY" >&2
    exit 1
fi

UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/qsg-${ENV_NAME}-close-watcher.service"
mkdir -p "$UNIT_DIR"

cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Qsg post-close final score watcher (${ENV_NAME}, issue #58)
After=default.target

[Service]
Type=simple
WorkingDirectory=${SERVICE_DIR}
ExecStart=${VENV_PY} -m app.runner.close_watcher
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1
Environment=IMMUTABLE_DB=\${IMMUTABLE_DB:-/nas/qsg_monitor/state/immutable.db}
Environment=QSG_CLOSE_FACTOR_DIR=\${QSG_CLOSE_FACTOR_DIR:-/nas/qsg_monitor/runtime/factors-close}

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now "qsg-${ENV_NAME}-close-watcher"

echo "已安装并启动: qsg-${ENV_NAME}-close-watcher"
echo "  日志: journalctl --user -u qsg-${ENV_NAME}-close-watcher -f"
echo "  状态: /nas/qsg_monitor/status/close_watcher.json"
echo "  回滚: systemctl --user stop qsg-${ENV_NAME}-close-watcher"

#!/usr/bin/env bash
# 安装例行 crontab（每交易日）：
#   1) 15:05  导出全量 tick（收盘后）
#   2) 08:50  重启后端 qsg-main-backend——换日：重拉 quote-ingest / qsg-signal-live，
#             重建共享内存段与因子最新值表（顺带释放长驻内存）。
#             背景见 qsg-aggregation docs/plan_realtime_factor_shm.md（服务常驻
#             不换日会读旧日期库）。
# 运行：./install_cron.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXPORT_SCRIPT="$SCRIPT_DIR/export_today_tick.sh"
RESTART_UNIT="${QSG_BACKEND_UNIT:-qsg-main-backend}"

if [[ ! -f "$EXPORT_SCRIPT" ]]; then
    echo "错误：找不到 $EXPORT_SCRIPT"
    exit 1
fi

# crontab 条目
EXPORT_ENTRY="5 15 * * 1-5 $EXPORT_SCRIPT >> /nas/qsg_monitor/logs/cron_export.log 2>&1"
# cron 无登录会话，systemctl --user 需显式 XDG_RUNTIME_DIR
RESTART_ENTRY="50 8 * * 1-5 XDG_RUNTIME_DIR=/run/user/\$(id -u) systemctl --user restart ${RESTART_UNIT}.service >> /nas/qsg_monitor/logs/cron_restart.log 2>&1"

echo "准备添加以下 crontab 条目："
echo "  $EXPORT_ENTRY"
echo "  $RESTART_ENTRY"
echo ""
echo "说明："
echo "  - 15:05 导出当天全量 tick（收盘后 5 分钟）"
echo "  - 08:50 重启 $RESTART_UNIT（换日：重拉两条 ingest 链路 + 重建共享内存段）"
echo "  - 日志追加到 /nas/qsg_monitor/logs/cron_*.log"
echo "  - 若 systemctl --user 在 cron 下不可用，可改 systemd timer 或调整 XDG_RUNTIME_DIR"
echo ""
read -p "是否添加到 crontab？(y/N) " -n 1 -r
echo
if [[ ! $REPLY =~ ^[Yy]$ ]]; then
    echo "已取消"
    exit 0
fi

# 添加到 crontab（先按脚本/单元名去重，避免重复安装）
(
    crontab -l 2>/dev/null | grep -v "$EXPORT_SCRIPT" | grep -v "restart ${RESTART_UNIT}" || true
    echo "$EXPORT_ENTRY"
    echo "$RESTART_ENTRY"
) | crontab -
echo "✓ 已添加到 crontab"
echo ""
echo "当前 crontab 内容："
crontab -l

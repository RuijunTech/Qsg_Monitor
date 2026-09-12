#!/usr/bin/env bash
# 安装每日收盘后自动导出 tick 的 crontab
# 运行：./install_cron.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXPORT_SCRIPT="$SCRIPT_DIR/export_today_tick.sh"

if [[ ! -f "$EXPORT_SCRIPT" ]]; then
    echo "错误：找不到 $EXPORT_SCRIPT"
    exit 1
fi

# crontab 条目：每个交易日 15:05 触发（收盘后 5 分钟）
CRON_ENTRY="5 15 * * 1-5 $EXPORT_SCRIPT >> /nas/qsg_monitor/logs/cron_export.log 2>&1"

echo "准备添加以下 crontab 条目："
echo "  $CRON_ENTRY"
echo ""
echo "说明："
echo "  - 每周一至周五 15:05 触发（收盘后 5 分钟）"
echo "  - 自动用当天日期导出全量 tick"
echo "  - 日志追加到 /nas/qsg_monitor/logs/cron_export.log"
echo ""
read -p "是否添加到 crontab？(y/N) " -n 1 -r
echo
if [[ ! $REPLY =~ ^[Yy]$ ]]; then
    echo "已取消"
    exit 0
fi

# 添加到 crontab（避免重复）
(crontab -l 2>/dev/null | grep -v "$EXPORT_SCRIPT"; echo "$CRON_ENTRY") | crontab -
echo "✓ 已添加到 crontab"
echo ""
echo "当前 crontab 内容："
crontab -l

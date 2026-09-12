#!/usr/bin/env bash
# 每日收盘后导出全量 tick 数据（由 cron 15:05 调度）
# 用法：TRADE_DATE=20260911 ./export_today_tick.sh
#      或让脚本自动用今天日期

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_PYTHON="$PROJECT_ROOT/service/.venv/bin/python"

TRADE_DATE="${TRADE_DATE:-$(date +%Y%m%d)}"
MDBX_DIR="/srv/quote/data/$TRADE_DATE"
OUT_DIR="/nas/qsg_monitor/csv/live-quote/$TRADE_DATE"
LOG_DIR="/nas/qsg_monitor/logs"
LOG_FILE="$LOG_DIR/export_tick_$TRADE_DATE.log"

mkdir -p "$OUT_DIR" "$LOG_DIR"

echo "[$(date +'%Y-%m-%d %H:%M:%S')] 开始导出 $TRADE_DATE 全量 tick" | tee -a "$LOG_FILE"

if [[ ! -d "$MDBX_DIR" ]]; then
    echo "错误：MDBX 目录不存在 $MDBX_DIR" | tee -a "$LOG_FILE"
    exit 1
fi

# 稀疏复制 MDBX 到临时目录（避免锁冲突）
TMP_MDBX="/tmp/qsg_export_mdbx_$TRADE_DATE"
rm -rf "$TMP_MDBX"
mkdir -p "$TMP_MDBX"
echo "  稀疏复制 MDBX..." | tee -a "$LOG_FILE"
cp --sparse=always "$MDBX_DIR/mdbx.dat" "$TMP_MDBX/mdbx.dat" 2>&1 | tee -a "$LOG_FILE"

# 计算前一交易日（用于连板信息打印）
PREV_DATE=$("$VENV_PYTHON" -c "
from app.market.context import prev_trade_date
print(prev_trade_date('$TRADE_DATE') or '')
" 2>/dev/null || echo "")

# 调用 export_limit_ticks（无缓冲输出，直接写 NAS）
echo "  导出 tick CSV（limit_tick + tick）..." | tee -a "$LOG_FILE"
"$VENV_PYTHON" -u "$PROJECT_ROOT/tools/export_limit_ticks.py" \
    --dbdir "$TMP_MDBX" \
    --out "$OUT_DIR" \
    --trade-date "$TRADE_DATE" \
    ${PREV_DATE:+--prev-date "$PREV_DATE"} \
    2>&1 | tee -a "$LOG_FILE"

# 清理临时 MDBX
rm -rf "$TMP_MDBX"

echo "[$(date +'%Y-%m-%d %H:%M:%S')] 导出完成 $OUT_DIR" | tee -a "$LOG_FILE"
ls -lh "$OUT_DIR" | tee -a "$LOG_FILE"

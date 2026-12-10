#!/usr/bin/env bash
# 直接采样：全市场因子（11 支 .so）→ 只对 002086 跑 249 模型，记录 09:03→09:37
# 不启动后端 / Runner / 主库；Runner 的“池/入池”逻辑不参与，只验证模型分随行情变化。
set -uo pipefail
REPO="/home/liuhong/qbuild/Qsg_Monitor"
SERVICE="$REPO/service"
PY="$SERVICE/.venv/bin/python"
AGG="/home/liuhong/qbuild/qsg-aggregation/target/release"
DATE=20261204
CODE=002086
SPEED="${SPEED:-20}"
FACTOR_SEG=/dev/shm/qsg_direct_factors
AGG_SEG=/dev/shm/qsg_direct_agg
OUT="$REPO/logs/exp-002086-$DATE.direct.csv"
FLOG="$REPO/logs/exp-002086-$DATE.direct.factor.log"

rm -f "$FACTOR_SEG" "$AGG_SEG" "${AGG_SEG}_snapshot"
: > "$FLOG"

echo "▶ 因子宿主（全市场，speed=$SPEED，09:37 收尾）"
setsid nohup "$AGG/qsg-signal-live" \
    --db-root /srv/quote/data --date "$DATE" \
    --segment "$FACTOR_SEG" --slots 131072 --slot-size 4096 \
    --flush-interval-ms 200 --watchdog-anon-mb 1536 \
    --signal "$REPO/score_so/1204/libsnap_bid_total_diff.so" \
    --signal "$REPO/score_so/1204/libsnap_depth_book.so" \
    --signal "$REPO/score_so/1204/libsnap_large_orders.so" \
    --signal "$REPO/score_so/1204/libsnap_ma_momentum.so" \
    --signal "$REPO/score_so/1204/libsnap_px_location_speed.so" \
    --signal "$REPO/score_so/1204/libsnap_px_up_share.so" \
    --signal "$REPO/score_so/1204/libsnap_volatility.so" \
    --signal "$REPO/score_so/1204/libtouch_price_baseline.so" \
    --signal "$REPO/score_so/1204/libtrd_prev_bar_agg.so" \
    --signal "$REPO/score_so/1204/libuz_features.so" \
    --signal "$REPO/score_so/1204/libvwap_family.so" \
    --catchup --speed "$SPEED" --close-tick-time 09:37:00 \
    > "$FLOG" 2>&1 < /dev/null &
HOST_PID=$!

echo "▶ 快照写方（quote-ingest，只 002086）"
setsid nohup "$AGG/quote-ingest" "/srv/quote/data/$DATE" \
    --segment "$AGG_SEG" --start 1 --symbols "$CODE" \
    --catchup --speed "$SPEED" \
    > "$REPO/logs/exp-002086-$DATE.direct.qi.log" 2>&1 < /dev/null &
QI_PID=$!

for _ in $(seq 1 120); do
    ptr=$(cat "$FACTOR_SEG" 2>/dev/null || true)
    [ -n "$ptr" ] && [ -e "/dev/shm/${ptr#/dev/shm/}" ] && break
    sleep 0.5
done
[ -e "/dev/shm/$(cat "$FACTOR_SEG" 2>/dev/null | sed 's#^/dev/shm/##')" ] \
    && echo "▶ 因子段就绪" || { echo "✗ 因子段未就绪"; tail -n 20 "$FLOG"; kill -9 "$HOST_PID" "$QI_PID" 2>/dev/null; exit 1; }

echo "▶ 采样（每 0.5s）→ $OUT"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && MARKET_SNAPSHOT_SEGMENT="${AGG_SEG}_snapshot" \
       "$PY" "$REPO/scripts/_exp_002086_sampler.py" \
        "$FACTOR_SEG" "${AGG_SEG}_snapshot" "$SERVICE/models/limit_up_v3/v1/model" \
        "$CODE" "$OUT" 999999 900 ) &
SAMPLER_PID=$!

# 因子宿主退出（到 09:37）后收尾
while kill -0 "$HOST_PID" 2>/dev/null; do sleep 2; done
sleep 2
kill "$SAMPLER_PID" 2>/dev/null || true
kill -9 "$QI_PID" 2>/dev/null || true
sleep 1
echo "▶ 因子宿主已退出；样例："
grep -E "进度|written=" "$FLOG" | tail -3

echo "▶ 清理共享内存段"
rm -f "$FACTOR_SEG" "$AGG_SEG" "${AGG_SEG}_snapshot"
echo "完成：$OUT"

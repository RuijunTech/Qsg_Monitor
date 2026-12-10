#!/usr/bin/env bash
# 隔离实验：只算 002086 在 20261204 的 seal_prob（不碰主库/不起后端）
#
# 结构：
#   qsg-signal-live（11 支 .so）──► /dev/shm/qsg_exp_factors（256 槽，≈1MB）
#   quote-ingest（只 002086） ──► /dev/shm/qsg_exp_agg_snapshot（价格/涨幅）
#   multi_main ──► /tmp/qsg_exp_20261204.db（只含 registry + 002086 池行）
set -uo pipefail

REPO="/home/liuhong/qbuild/Qsg_Monitor"
SERVICE="$REPO/service"
PY="$SERVICE/.venv/bin/python"
AGG="/home/liuhong/qbuild/qsg-aggregation/target/release"
DATE=20261204
CODE=002086
TS_CODE=002086.SZ
SPEED="${SPEED:-2}"
TARGET_HMS=09:37:00
TARGET_SEC=$((9 * 3600 + 37 * 60))
EXP_DB=/tmp/qsg_exp_20261204.db
FACTOR_SEG=/dev/shm/qsg_exp_factors
SCORE_SEG=/dev/shm/qsg_exp_scores
AGG_SEG=/dev/shm/qsg_exp_agg
DATE_HINT=/tmp/qsg_exp_trade_date
CSV="$REPO/logs/exp-002086-$DATE.isolated.csv"

echo "▶ 1/6 准备隔离库 $EXP_DB"
rm -f "$EXP_DB" "$EXP_DB-wal" "$EXP_DB-shm" "$FACTOR_SEG" "$SCORE_SEG" "${AGG_SEG}_snapshot"
printf '%s' "$DATE" > "$DATE_HINT"
( cd "$SERVICE" && "$PY" - "$EXP_DB" <<'PY'
import sqlite3, sys
from app.persistence.schema import init_immutable_db
db = sys.argv[1]
init_immutable_db(db)
# 从主库复制 registry / 列配置（只读，几行）
main = sqlite3.connect("file:data/immutablev2.db?mode=ro", uri=True)
exp = sqlite3.connect(db)
for table in ("model_registry", "board_model_column"):
    cols = [r[1] for r in main.execute(f"PRAGMA table_info({table})")]
    rows = main.execute(f"SELECT * FROM {table}").fetchall()
    exp.executemany(
        f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
        rows,
    )
# 让 002086 从 09:30 就在池里（本轮只验证“分数随特征变化”，不验证入池）
exp.execute(
    "INSERT OR REPLACE INTO first_board_intraday_snapshot "
    "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?,?,?,?,?,?)",
    ("20261204", "002086.SZ", "09:30:00", 0.0, 0.0, 0.0),
)
exp.commit()
print("   registry=%d 列配置=%d 池行=1" % (
    exp.execute("SELECT COUNT(*) FROM model_registry").fetchone()[0],
    exp.execute("SELECT COUNT(*) FROM board_model_column").fetchone()[0],
))
exp.close(); main.close()
PY
)

echo "▶ 2/6 起因子宿主（只 002086，09:37 收尾）"
( cd "$SERVICE" && setsid nohup "$AGG/qsg-signal-live" \
    --db-root /srv/quote/data --date "$DATE" \
    --segment "$FACTOR_SEG" --slots 256 --slot-size 4096 \
    --flush-interval-ms 200 --watchdog-anon-mb 512 \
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
    --catchup --speed "$SPEED" --close-tick-time "$TARGET_HMS" \
    --symbols "$CODE" \
    > "$REPO/logs/exp-002086-$DATE.factor.log" 2>&1 < /dev/null & )

echo "▶ 3/6 起快照写方（quote-ingest，只 002086）"
( setsid nohup "$AGG/quote-ingest" "/srv/quote/data/$DATE" \
    --segment "$AGG_SEG" --start 1 --symbols "$CODE" \
    --catchup --speed "$SPEED" \
    > "$REPO/logs/exp-002086-$DATE.quote-ingest.log" 2>&1 < /dev/null & )

echo "▶ 4/6 等因子段 + 起 Runner（2s/轮）"
for _ in $(seq 1 60); do
    ptr=$(cat "$FACTOR_SEG" 2>/dev/null || true)
    [ -n "$ptr" ] && [ -e "/dev/shm/${ptr#/dev/shm/}" ] && break
    sleep 0.5
done
[ -e "/dev/shm/$(cat "$FACTOR_SEG" 2>/dev/null | sed 's#^/dev/shm/##')" ] \
    && echo "   因子段就绪" || { echo "✗ 因子段未就绪"; tail -n 20 "$REPO/logs/exp-002086-$DATE.factor.log"; exit 1; }

( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export IMMUTABLE_DB="$EXP_DB" \
              QSG_FACTOR_SEGMENT="$FACTOR_SEG" QSG_MODEL_FACTOR_SEGMENT="" \
              QSG_SCORES_V2="$SCORE_SEG" QSG_TRADE_DATE_FILE="$DATE_HINT" \
              QSG_MULTI_INTERVAL=1 QSG_MODELS_ROOT="$SERVICE/models" \
              MARKET_SNAPSHOT_SEGMENT="${AGG_SEG}_snapshot" \
    && setsid nohup .venv/bin/python -m app.runner.multi_main \
        > "$REPO/logs/exp-002086-$DATE.runner.log" 2>&1 < /dev/null & )
sleep 3
pgrep -f 'multi_mai[n]' >/dev/null && echo "   Runner 就绪" || { echo "✗ Runner 未启动"; tail -n 20 "$REPO/logs/exp-002086-$DATE.runner.log"; exit 1; }

echo "▶ 5/6 采样 → $CSV"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export IMMUTABLE_DB="$EXP_DB" MARKET_SNAPSHOT_SEGMENT="${AGG_SEG}_snapshot" \
    && "$PY" "$REPO/scripts/_exp_002086_poll.py" \
        "$DATE" "$TS_CODE" "$CSV" "$TARGET_SEC" 1500 )

echo "▶ 6/6 收尾"
for pat in 'qsg-signa[l]' 'quote-inges[t]' 'multi_mai[n]'; do
    for pid in $(pgrep -f "$pat" 2>/dev/null || true); do kill -9 "$pid" 2>/dev/null || true; done
done
echo "完成：$CSV"

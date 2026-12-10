#!/usr/bin/env bash
# exp-002086-20261204.sh · 只回放 002086，观察 +7% → 涨停期间 seal_prob 是否变化
#
# 用法: bash scripts/exp-002086-20261204.sh [DATE] [CODE] [SPEED]
#   DATE  默认 20261204
#   CODE  默认 002086（6 位，不带后缀）
#   SPEED 默认 2（2 倍速；09:30→09:37 约 3.5 分钟墙钟）
#
# 内存纪律：
#   - --symbols 只喂 1 只票，因子段槽数压到 256（≈1MB，默认 131072×4096=512MB）；
#   - 不读大日志；输出 CSV 每 0.5s 一行（7 分钟 ≈ 800 行）；
#   - 切 replay 会 reset 整个交易日；先整日备份到 logs/exp-002086-<date>.backup.json，
#     实验结束后把非实验行 INSERT OR IGNORE 回去。
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE="$REPO_ROOT/service"
PY="$SERVICE/.venv/bin/python"
DATE="${1:-20261204}"
CODE="${2:-002086}"
SPEED="${3:-2}"
TS_CODE="${CODE}.SZ"
TARGET_HMS="${TARGET_HMS:-09:37:00}"
TARGET_SEC="$((10#${TARGET_HMS%%:*} * 3600 + 10#${TARGET_HMS:3:2} * 60))"
TIMEOUT="${TIMEOUT:-600}"
PORT="${PORT:-7010}"
LOG_DIR="$REPO_ROOT/logs"
BACKEND_LOG="$LOG_DIR/exp-002086-$DATE.backend.log"
RUNNER_LOG="$LOG_DIR/exp-002086-$DATE.runner.log"
AUDIT_LOG="$LOG_DIR/score-audit/exp-002086-$DATE.jsonl"
OUT_CSV="$LOG_DIR/exp-002086-$DATE.csv"
BACKUP="$LOG_DIR/exp-002086-$DATE.backup.json"
mkdir -p "$LOG_DIR" "$LOG_DIR/score-audit"

echo "▶ 实验 date=$DATE code=$TS_CODE speed=$SPEED target=$TARGET_HMS"

# ── 1. 停旧进程：先杀端口占用者（--reload 会留下 orphan spawn 子进程）──────
for p in 7001 "$PORT"; do
    fuser -k "${p}/tcp" 2>/dev/null || true
done
pkill -9 -f 'uvicorn app.main:app' 2>/dev/null || true
pkill -9 -f 'app.runner.multi_main' 2>/dev/null || true
pkill -9 -f 'qsg-signal-live' 2>/dev/null || true
pkill -9 -f 'quote-ingest' 2>/dev/null || true
sleep 1
for pat in \
    '^[^ ]*uvicorn app\.main:app ' \
    '^[^ ]*/python[0-9.]* [^ ]*uvicorn app\.main:app ' \
    '^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$' \
    '^(/[^ ]*/)?qsg-signal-live( |$)' \
    '^(/[^ ]*/)?quote-ingest( |$)'; do
    for pid in $(pgrep -f "$pat" 2>/dev/null || true); do
        echo "   kill $pid ($pat)"
        kill -9 "$pid" 2>/dev/null || true
    done
done
sleep 2
bash "$REPO_ROOT/scripts/cleanup-shm-segments.sh" --quiet || true

# ── 2. 备份当日全部相关行（切 replay 会 reset 整个交易日），再清 latch ────
( cd "$SERVICE" && set -a && source .env.dev && set +a && "$PY" - "$DATE" "$TS_CODE" "$BACKUP" <<'PY'
import json, os, sqlite3, sys
from pathlib import Path
date, code, backup = sys.argv[1], sys.argv[2], sys.argv[3]
db = os.environ["IMMUTABLE_DB"]
tables = [
    "first_board_auction_snapshot", "first_board_intraday_snapshot",
    "consecutive_auction_snapshot", "consecutive_intraday_snapshot",
    "capacity_mode_snapshot", "tipping_mode_snapshot", "user_strategy_snapshot",
    "model_score_latest", "strategy_score", "model_score_close",
    "limit_up_first_log",
]
conn = sqlite3.connect(db, timeout=30)
dump = {}
for t in tables:
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
        rows = conn.execute(f"SELECT * FROM {t} WHERE trade_date=?", (date,)).fetchall()
        dump[t] = {"columns": cols, "rows": rows}
        print(f"   {t}: 备份 {len(rows)} 行")
    except sqlite3.Error as exc:
        print(f"   {t}: 跳过（{exc}）")
conn.close()
Path(backup).write_text(json.dumps(dump, ensure_ascii=False, default=str), encoding="utf-8")

# latch：该票若已在「已入板记档」里，先移除（只影响展示，不影响打分）。
latch = Path(db).parent / f"board_admitted_{date}.json"
if latch.is_file():
    Path(str(latch) + ".expbackup").write_text(latch.read_text(encoding="utf-8"), encoding="utf-8")
    data = json.loads(latch.read_text(encoding="utf-8"))
    changed = False
    for table, codes in data.items():
        if isinstance(codes, list) and code in codes:
            codes.remove(code)
            changed = True
    if changed:
        latch.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print(f"   latch: 移除 {code}")
PY
)

# ── 3. 起后端（只喂 002086；到 09:37 自动收尾）────────────────────────
: > "$BACKEND_LOG"; : > "$RUNNER_LOG"; : > "$AUDIT_LOG"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export QSG_CLOSE_TICK_TIME="$TARGET_HMS" QSG_CLOSE_GRACE_MS=0 \
              QSG_SIGNAL_LIVE_SYMBOLS="$CODE" \
              QSG_FACTOR_SLOTS_LIVE=256 QSG_FACTOR_SLOT_SIZE_LIVE=4096 \
              QSG_FACTOR_FLUSH_MS=200 \
              TICK_CONSUME_LIGHT=1 BOARD_SNAPSHOT_WRITE_S=1 \
              QSG_SCORE_AUDIT=1 QSG_SCORE_AUDIT_PATH="$AUDIT_LOG" \
              QSG_TRADE_DATE_FILE=/dev/shm/qsg_trade_date \
    && unset QSG_SIGNAL_LIVE_SPEED \
    && setsid nohup .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
        >> "$BACKEND_LOG" 2>&1 < /dev/null & )
code=""
for _ in $(seq 1 60); do
    code=$(curl -s -m 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORT/health || true)
    [ "$code" = "200" ] && break
    sleep 1
done
[ "$code" = "200" ] || { echo "✗ 后端未就绪"; tail -n 20 "$BACKEND_LOG"; exit 1; }
if grep -q "address already in use" "$BACKEND_LOG"; then
    echo "✗ 端口 $PORT 被占用"; tail -n 10 "$BACKEND_LOG"; exit 1
fi
echo "▶ 后端就绪（port=$PORT）"

# ── 4. 切 replay（先起因子宿主，再起快照写方/Runner）────────────────────
curl -s -m 240 -X POST "http://127.0.0.1:$PORT/quote/mode" \
    -H 'Content-Type: application/json' \
    -d "{\"mode\":\"replay\",\"date\":\"$DATE\",\"speed\":$SPEED}" \
    | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("   mode=%s speed=%s degraded=%r" % (d.get("mode"), d.get("speed"), d.get("signal_ingest_degraded")))' || true
for _ in $(seq 1 60); do
    ptr=$(cat /dev/shm/qsg_factors_live_step1 2>/dev/null || true)
    if [ -n "$ptr" ] && [ -e "/dev/shm/${ptr#/dev/shm/}" ]; then break; fi
    sleep 0.5
done
[ -e "/dev/shm/$(cat /dev/shm/qsg_factors_live_step1 2>/dev/null | sed 's#^/dev/shm/##')" ] \
    && echo "▶ 因子段就绪" || { echo "✗ 因子段未就绪"; tail -n 20 "$BACKEND_LOG"; exit 1; }

# ── 4b. 起旧 quote-ingest（只供全市场快照段；dev 新链路没有快照写方）──────
# Runner 的池外候选集 `admit_candidates()` 读 `/dev/shm/..._snapshot`；
# 不启动它，分数驱动入池就永远是空集（这也是 dev 回放里“没涨停就没分”的真实原因）。
QI_LOG="$LOG_DIR/exp-002086-$DATE.quote-ingest.log"
: > "$QI_LOG"
( set -a; source "$SERVICE/.env.dev"; set +a \
    && setsid nohup /home/liuhong/qbuild/qsg-aggregation/target/release/quote-ingest \
        "/srv/quote/data/$DATE" \
        --segment /dev/shm/qsg_agg_step1 \
        --start 1 --symbols "$CODE" --catchup --speed "$SPEED" \
        >> "$QI_LOG" 2>&1 < /dev/null & )
sleep 2
pgrep -f 'quote-inges[t]' >/dev/null && echo "▶ 快照写方（quote-ingest）就绪" || echo "⚠ 快照写方未启动（分数驱动入池不可用）"

# ── 5. 起 Runner（2s 一轮，方便采样）───────────────────────────────────
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export QSG_MULTI_INTERVAL=2 QSG_MODELS_ROOT="$SERVICE/models" \
    && setsid nohup .venv/bin/python -m app.runner.multi_main \
        >> "$RUNNER_LOG" 2>&1 < /dev/null & )
sleep 3
pgrep -f 'multi_mai[n]' >/dev/null && echo "▶ Runner 就绪" || { echo "✗ Runner 未启动"; exit 1; }

# ── 6. 采样（价格/涨幅/seal_prob）──────────────────────────────────────
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && "$PY" "$REPO_ROOT/scripts/_exp_002086_poll.py" \
        "$DATE" "$TS_CODE" "$OUT_CSV" "$TARGET_SEC" "$TIMEOUT" )

# ── 7. 收尾 ─────────────────────────────────────────────────────────────
for pat in \
    '^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$' \
    '^(/[^ ]*/)?qsg-signal-live( |$)' \
    '^(/[^ ]*/)?quote-ingest( |$)' \
    '^[^ ]*uvicorn app\.main:app ' \
    '^[^ ]*/python[0-9.]* [^ ]*uvicorn app\.main:app '; do
    for pid in $(pgrep -f "$pat" 2>/dev/null || true); do kill -9 "$pid" 2>/dev/null || true; done
done

# ── 8. 恢复当日其它标的的行（INSERT OR IGNORE：实验写出的 002086 行保留）──
if [ "${RESTORE:-1}" != "0" ] && [ -f "$BACKUP" ]; then
    ( cd "$SERVICE" && set -a && source .env.dev && set +a && "$PY" - "$BACKUP" <<'PY'
import json, os, sqlite3, sys
from pathlib import Path
dump = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
conn = sqlite3.connect(os.environ["IMMUTABLE_DB"], timeout=30)
for table, data in dump.items():
    cols = data.get("columns") or []
    rows = data.get("rows") or []
    if not cols or not rows:
        continue
    sql = (f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) "
           f"VALUES ({','.join('?' * len(cols))})")
    try:
        conn.executemany(sql, rows)
    except sqlite3.Error as exc:
        print(f"   恢复 {table} 失败：{exc}")
conn.commit()
conn.close()
print("   当日备份行已恢复（实验产生的 002086 行保留）")
PY
    )
    LATCH="$SERVICE/data/board_admitted_$DATE.json"
    [ -f "$LATCH.expbackup" ] && mv -f "$LATCH.expbackup" "$LATCH"
fi
echo "▶ 完成：$OUT_CSV"

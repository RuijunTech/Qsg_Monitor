#!/usr/bin/env bash
# replay-audit-20261203.sh · 全速回放某一交易日，并落「涨停打分 / 入池」审计日志
#
# 用法：bash scripts/replay-audit-20261203.sh [YYYYMMDD] [SPEED]
#   SPEED=0（默认）= 全速（因子宿主全速读 MDBX，tick 由管道背压节流）；N>0 = 按 tick.time 还原 N 倍速。
#   审计日志：logs/score-audit/score-audit-<DATE>.jsonl
#
# 数据链（quote-ingest 已退役，见 docs/plan_remove_quote_ingest.md）：
#   后端 → SignalIngestManager 拉起 `qsg-signal-live`（唯一 MDBX 读者）
#        → 因子段 /dev/shm/qsg_factors_*  +  stdout tick 流 → tick_cache/看板
#   所以本脚本**不再单独拉起任何行情进程**，只负责：清表 → 起后端 → 切 replay → 起 Runner → 监控 → 收尾。
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE="$REPO_ROOT/service"
PY="$SERVICE/.venv/bin/python"
DATE="${1:-20261203}"
SPEED="${2:-0}"
TARGET="15:00:00"
LOG_DIR="$REPO_ROOT/logs"
BACKEND_LOG="$LOG_DIR/backend-dev.log"
RUNNER_LOG="$LOG_DIR/multi-runner.log"
AUDIT_DIR="$LOG_DIR/score-audit"
AUDIT_LOG="$AUDIT_DIR/score-audit-$DATE.jsonl"
RUN_LOG="$LOG_DIR/replay-$DATE-audit.log"
mkdir -p "$LOG_DIR" "$AUDIT_DIR"
rm -f "$AUDIT_LOG"
exec >> "$RUN_LOG" 2>&1

ts() { TZ=Asia/Shanghai date '+%F %T'; }
log() { echo "[$(ts)] $*"; }

kill_all() {
    # 用锚定路径匹配，避免误伤命令行里恰好带这些字样的 shell（踩过：清理把调用者自己杀了）。
    for pat in '^[^ ]*uvicorn app\.main:app ' \
               '^[^ ]*/python[0-9.]* [^ ]*uvicorn app\.main:app ' \
               '^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$' \
               '^(/[^ ]*/)?qsg-signal-live( |$)'; do
        for pid in $(pgrep -f "$pat" 2>/dev/null || true); do
            kill -9 "$pid" 2>/dev/null || true
        done
    done
    # `--reload` 的 dev 后端：杀掉 supervisor 后 reload 出来的子进程仍占着 7001
    # （实测：新后端 bind 报 Errno 98 → 悄悄退出，脚本却对着旧后端发 replay 请求，
    #  旧后端没有 QSG_SCORE_AUDIT / QSG_CLOSE_TICK_TIME，于是「回放有 tick 但没有打分」）。
    # 所以按端口占用再杀一遍，直到端口释放。
    for _ in $(seq 1 10); do
        holders=$(ss -tlnpH 2>/dev/null | grep ':7001 ' | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u || true)
        [ -z "$holders" ] && break
        for pid in $holders; do kill -9 "$pid" 2>/dev/null || true; done
        sleep 1
    done
}
cleanup() {
    log "cleanup: 停后端 / Runner / 因子宿主"
    kill_all
}
trap cleanup EXIT

log "===== replay audit date=$DATE speed=$SPEED target=$TARGET ====="
log "审计日志：$AUDIT_LOG"

# ── 1. 停掉旧进程 ─────────────────────────────────────────────────────
log "1/7 停止旧进程"
kill_all
if ss -tlnH 2>/dev/null | grep -q ':7001 '; then
    log "失败：7001 仍被占用，回放会打到旧后端（不打分/不审计）"
    exit 1
fi

# ── 2. 生成快速回放符号集（只给因子宿主）────────────────────────────────
log "2/7 生成因子链符号集（上限 ~250 只，避免 5000+ 只跑几十分钟）"
SYMBOLS=$( cd "$SERVICE" && set -a && source .env.dev && set +a && "$PY" - "$DATE" <<'PY'
import os, sqlite3, sys
date = sys.argv[1]
db = os.getenv("IMMUTABLE_DB", "")
codes = set()
if db and os.path.exists(db):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    tables = [
        "seal_event", "stock_status", "daily_limit",
        "first_board_auction_snapshot", "consecutive_auction_snapshot",
        "first_board_intraday_snapshot", "consecutive_intraday_snapshot",
        "capacity_mode_snapshot", "tipping_mode_snapshot", "user_strategy_snapshot",
        "model_score_latest",
    ]
    for table in tables:
        try:
            rows = conn.execute(
                f"SELECT DISTINCT ts_code FROM {table} WHERE trade_date = ?", (date,)
            ).fetchall()
        except sqlite3.Error:
            continue
        codes.update(str(r[0]) for r in rows if r and r[0])
    try:
        rows = conn.execute(
            "SELECT ts_code, bid_p, pre_close, upper_limit FROM auction_limit WHERE trade_date = ?",
            (date,),
        ).fetchall()
        for code, bid, pre, up in rows:
            if bid and pre and up and up > pre and (bid - pre) / (up - pre) >= 0.7:
                codes.add(str(code))
    except sqlite3.Error:
        pass
    conn.close()
short = sorted({c.split(".")[0] for c in codes if c.endswith((".SH", ".SZ", ".BJ"))})
print(",".join(short))
print(f"symbols={len(short)}", file=sys.stderr)
PY
)
log "因子链符号数：$(echo -n "$SYMBOLS" | tr ',' '\n' | wc -l)"

# ── 3. 清共享内存段 / 游标 / 当日表 ───────────────────────────────────
log "3/7 清共享内存段 + 当日看板/分数表"
bash "$REPO_ROOT/scripts/cleanup-shm-segments.sh" || true
( cd "$SERVICE" && set -a && source .env.dev && set +a && "$PY" - "$DATE" <<'PY'
import sys
from app.board.sources import reset_board_snapshots, reset_score_snapshots
d = sys.argv[1]
print(f"board 删除 {reset_board_snapshots(d)} 行 / score 删除 {reset_score_snapshots(d)} 行")
PY
) || log "清理表失败（继续）"

# ── 3. 写提示文件（宿主用它判断给哪一天出因子）──────────────────────
printf '%s' "$DATE" > /dev/shm/qsg_trade_date

# ── 4. 起后端（宿主由后端 supervisor 拉起）────────────────────────────
# 日志切新文件：先 mv 再 truncate。mv 只改路径，旧进程仍持有旧 inode；新文件必须
# 是空的，否则监控会把上一轮残留的 tick_hwm 当成本轮进度。
if [ -f "$BACKEND_LOG" ]; then
    mv -f "$BACKEND_LOG" "$BACKEND_LOG.prev"
fi
: > "$BACKEND_LOG"
log "4/7 起后端（QSG_CLOSE_TICK_TIME=$TARGET, QSG_SCORE_AUDIT=1）"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export QSG_CLOSE_TICK_TIME="$TARGET" QSG_CLOSE_GRACE_MS=0 \
              TICK_CONSUME_LIGHT=1 QSG_SCORE_AUDIT=1 \
              QSG_FACTOR_FLUSH_MS=200 \
              QSG_SCORE_AUDIT_FACTOR_SEGMENT=/dev/shm/qsg_factors_live_step1 \
              QSG_SCORE_AUDIT_MODEL_DIR="$SERVICE/models/limit_up_v3/v1/model" \
              QSG_SCORE_AUDIT_START_TIME=09:30:00 \
              QSG_SIGNAL_LIVE_SYMBOLS="$SYMBOLS" QSG_SCORE_AUDIT_PATH="$AUDIT_LOG" \
              QSG_TRADE_DATE_FILE=/dev/shm/qsg_trade_date \
    && unset QSG_SIGNAL_LIVE_SPEED \
    && setsid nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 7001 \
        >> "$BACKEND_LOG" 2>&1 < /dev/null & )
CODE=""
for _ in $(seq 1 60); do
    CODE=$(curl -s -m 2 -o /dev/null -w '%{http_code}' http://localhost:7001/health || true)
    [ "$CODE" = "200" ] && break
    sleep 1
done
[ "$CODE" = "200" ] || { log "后端未就绪 code=$CODE"; exit 1; }
log "后端就绪"

# ── 5. 起 Runner（审计消费者：分数段 → model_score_latest + JSONL）─────
log "5/7 起 MultiRunner（只出分；审计在 backend 事件线程）"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export QSG_SCORE_AUDIT=0 QSG_MULTI_INTERVAL=5 \
              QSG_MODELS_ROOT="$SERVICE/models" \
    && setsid nohup .venv/bin/python -m app.runner.multi_main \
        >> "$RUNNER_LOG" 2>&1 < /dev/null & )
sleep 3
log "Runner 状态：$(pgrep -f 'python[0-9.]* -m app\.runner\.multi_main' | tr '\n' ' ' || true)"
log "因子宿主状态：$(pgrep -f '(^|/)qsg-signal-live ' | tr '\n' ' ' || true)"

# ── 6. 切 replay（宿主从第一条读 MDBX）────────────────────────────────
log "6/7 切换 replay（date=$DATE speed=$SPEED）"
curl -s -m 240 -X POST http://localhost:7001/quote/mode \
    -H 'Content-Type: application/json' \
    -d "{\"mode\":\"replay\",\"date\":\"$DATE\",\"speed\":$SPEED}" \
    | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("   mode=%s speed=%s degraded=%r" % (d.get("mode"), d.get("speed"), d.get("signal_ingest_degraded")))' || true

# ── 7. 监控（等宿主到收盘；最多 2 小时）────────────────────────────────
log "7/7 监控回放进度（宿主 进度 tick_hwm=）"
# 基线行号：日志文件可能是上一轮进程的旧 inode（多进程共用 fd 时 mv 不会换掉它们的
# 写入目标），尾部可能残留久的 tick_hwm=15:00:00，直接 grep 会把「开跑 0 秒」误判成
# 已到收盘（实测踩过：刚切 replay 就打印 host=15:00:00 → 立即收尾）。
# 所以只解析「启动监控之后」新写入的行。
BASE_LINES=$(wc -l < "$BACKEND_LOG" 2>/dev/null || echo 0)
FINAL=""
for i in $(seq 1 1440); do
    POS=$(tail -n +$((BASE_LINES + 1)) "$BACKEND_LOG" 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' \
          | grep -oE 'tick_hwm=[0-9]{2}:[0-9]{2}:[0-9]{2}' | tail -1 | cut -d= -f2 || true)
    LINES=$( [ -f "$AUDIT_LOG" ] && wc -l < "$AUDIT_LOG" 2>/dev/null || echo 0 )
    log "监控 #$i host=$POS audit_lines=$LINES"
    FINAL="$POS"
    # 宿主正常退出（收盘 / close-tick-time 到点）= 回放结束的判据
    if ! pgrep -f '(^|/)qsg-signal-live ' >/dev/null 2>&1; then
        log "因子宿主已退出（host=$POS），等 20s 让 Runner/审计收尾"
        sleep 20
        break
    fi
    if [ -n "$POS" ] && { [[ "$POS" > "$TARGET" ]] || [[ "$POS" == "$TARGET" ]]; }; then
        log "宿主已到 $TARGET（host=$POS），等 20s 让 Runner/审计收尾"
        sleep 20
        break
    fi
    sleep 5
done

log "回放结束：host=$FINAL 审计日志 $AUDIT_LOG"
[ -f "$AUDIT_LOG" ] && wc -l "$AUDIT_LOG" || true
"$PY" - "$AUDIT_LOG" <<'PY' || true
import json, sys
from collections import Counter
path = sys.argv[1]
counts = Counter()
rules = Counter()
for line in open(path, encoding='utf-8'):
    try:
        item = json.loads(line)
    except Exception:
        continue
    counts[item.get('event')] += 1
    if item.get('event') == 'pool_admit':
        rules[item.get('matched_rule')] += 1
print('events:', dict(counts))
print('admit matched_rule:', dict(rules))
PY

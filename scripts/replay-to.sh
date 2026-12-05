#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# replay-to.sh  ·  把当日行情回放到指定时刻、定点停住、校验落点、打印 249 参数
#
# 用法:
#   scripts/replay-to.sh 09:31                        # 回到 09:31:00，自动挑看板第一只票
#   scripts/replay-to.sh 09:31 --symbol 002156.SZ     # 指定票
#   scripts/replay-to.sh 14:00 --date 20261124 --speed 10
#   scripts/replay-to.sh 09:31 --interval 3           # 回放进度每 3 秒打一行
#
# 流程（固定顺序，**中途不再手工冻/恢复**）:
#   1. 停掉 后端 / 两条链路 / Runner
#   2. 清当日 6 张看板快照表 + model_score_latest
#   3. 起后端（无 --reload），带 QSG_CLOSE_TICK_TIME=<目标>（只对 qsg-signal-live 生效）
#   4. POST /quote/mode {replay, speed}      → 两条链路都从当日第一条按倍速回放
#   5. 起 MultiRunner
#   6. **回放监控**：每 N 秒打印「快照段市场时间 / 因子段进度 / 距离目标」；
#      因子链到点靠 --close-tick-time **自己收尾退出**（落点与墙钟无关）；
#      快照链不支持该参数 → 以「快照段 market_time ≥ 目标」为判据**只冻一次**
#   7. 校验落点（快照段 / 因子段 / 6 张表 max(time) / 当日打分行数）
#   8. **暂停后打印 249 个参数**（自动挑看板里封板概率最高的那只，或 --symbol 指定）
#
# 为什么不用 SIGSTOP 定点因子链：配速是虚拟时钟锚点，冻结期间墙钟照走，恢复后
# 会冲刺追墙钟（实测 28×/42×），落点不可控。--close-tick-time 按交易所时间截断。
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE="$REPO_ROOT/service"
PY="$SERVICE/.venv/bin/python"
LOG_DIR="$REPO_ROOT/logs"
BACKEND_LOG="$LOG_DIR/backend-dev.log"
RUNNER_LOG="$LOG_DIR/multi-runner.log"
mkdir -p "$LOG_DIR"

TARGET="${1:-}"
shift || true
[ -n "$TARGET" ] || { echo "用法: $0 HH:MM [--date YYYYMMDD] [--speed N] [--symbol CODE] [--interval S]"; exit 2; }
[[ "$TARGET" =~ ^[0-9]{1,2}:[0-9]{2}$ ]] || { echo "时间格式应为 HH:MM，例如 09:31"; exit 2; }
HH="$((10#${TARGET%%:*}))"; MM="$((10#${TARGET##*:}))"
TARGET_HHMM="$(printf '%02d:%02d' "$HH" "$MM")"
TARGET_HMS="${TARGET_HHMM}:00"
TARGET_SEC="$((10#$HH * 3600 + 10#$MM * 60))"

# 默认交易日：优先提示文件，但**必须**在 /srv/quote/data 下有对应库目录，
# 否则退回最新的日期目录（提示文件可能是上一次回放留下的旧值，实测踩过：
# 残留 20260909 导致回放了一个没有数据的日期）。
DATE="$(cat /dev/shm/qsg_trade_date 2>/dev/null || true)"
if [ -z "$DATE" ] || [ ! -d "/srv/quote/data/$DATE" ]; then
    DATE="$(ls /srv/quote/data 2>/dev/null | sort | tail -1)"
fi
[ -n "$DATE" ] || DATE="$(date +%Y%m%d)"
SPEED=10; SYMBOL=""; INTERVAL=5; TIMEOUT=1200
while [ $# -gt 0 ]; do
    case "$1" in
        --date)     DATE="$2"; shift 2 ;;
        --speed)    SPEED="$2"; shift 2 ;;
        --symbol)   SYMBOL="$2"; shift 2 ;;
        --interval) INTERVAL="$2"; shift 2 ;;
        --timeout)  TIMEOUT="$2"; shift 2 ;;
        *) echo "未知参数: $1"; exit 2 ;;
    esac
done

step() { printf '\n\033[1m▶ %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
bad()  { printf '   \033[31m✗\033[0m %s\n' "$*"; }

kill_all() {
    for pat in 'uvicor[n] app\.main' 'qsg-signa[l]' 'quote-inges[t]' 'bin/quote_liv[e]' 'multi_mai[n]'; do
        for pid in $(pgrep -f "$pat" || true); do kill -9 "$pid" 2>/dev/null || true; done
    done
}

# ── 1. 停 ───────────────────────────────────────────────────────────────────
step "1/7 停止后端 / 两条链路 / Runner"
kill_all; sleep 2
ss -tln 2>/dev/null | grep -q ':7001' && { bad "7001 仍被占用"; exit 1; } || ok "7001 已释放"

# ── 2. 清表 ─────────────────────────────────────────────────────────────────
step "2/7 清当日快照表 + 打分（date=$DATE）"
( cd "$SERVICE" && set -a && source .env.dev && set +a && "$PY" - "$DATE" <<'PY'
import sys
from app.board.sources import reset_board_snapshots, reset_score_snapshots
d = sys.argv[1]
print(f"   board 删除 {reset_board_snapshots(d)} 行 / score 删除 {reset_score_snapshots(d)} 行")
PY
)

# ── 3. 起后端 ───────────────────────────────────────────────────────────────
step "3/7 起后端（无 --reload，QSG_CLOSE_TICK_TIME=$TARGET_HMS）"
# 每次回放用新日志：旧日志已 1GB+，持续追加既吃磁盘，也让监控/校验的尾部读取成本失控。
if [ -f "$BACKEND_LOG" ]; then
    mv -f "$BACKEND_LOG" "$BACKEND_LOG.prev"
fi
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && export QSG_CLOSE_TICK_TIME="$TARGET_HMS" QSG_CLOSE_GRACE_MS=0 \
    && unset QSG_SIGNAL_LIVE_SPEED \
    && setsid nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 7001 \
        >> "$BACKEND_LOG" 2>&1 < /dev/null & )
code=""
for _ in $(seq 1 60); do
    code=$(curl -s -m 2 -o /dev/null -w '%{http_code}' http://localhost:7001/health || true)
    [ "$code" = "200" ] && break
    sleep 1
done
[ "$code" = "200" ] && ok "后端就绪" || { bad "后端未就绪"; exit 1; }

# ── 4. 切 replay ────────────────────────────────────────────────────────────
step "4/7 切换 replay（date=$DATE speed=${SPEED}）"
curl -s -m 240 -X POST http://localhost:7001/quote/mode \
    -H 'Content-Type: application/json' \
    -d "{\"mode\":\"replay\",\"date\":\"$DATE\",\"speed\":$SPEED}" \
    | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("   mode=%s speed=%s degraded=%r" % (d["mode"], d["speed"], d["signal_ingest_degraded"]))'

# ── 5. 起 Runner ────────────────────────────────────────────────────────────
step "5/7 起 MultiRunner"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && QSG_MODELS_ROOT="$SERVICE/models" \
       setsid nohup .venv/bin/python -m app.runner.multi_main >> "$RUNNER_LOG" 2>&1 < /dev/null & )
sleep 3
pgrep -f 'multi_mai[n]' >/dev/null && ok "Runner 已启动" || bad "Runner 未启动"

# ── 6. 回放监控 + 定点 ──────────────────────────────────────────────────────
step "6/7 回放监控（每 ${INTERVAL}s）→ 目标 $TARGET_HMS"
( cd "$SERVICE" && set -a && source .env.dev && set +a && \
  "$PY" - "$TARGET_SEC" "$INTERVAL" "$TIMEOUT" "$BACKEND_LOG" <<'PY'
import datetime, os, re, signal, subprocess, sys, time

target, interval, timeout = int(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3])
log_path = sys.argv[4]
ansi = re.compile(r'\x1b\[[0-9;]*m')
prog = re.compile(r'pos=(\d\d):(\d\d):(\d\d)')
hwm = re.compile(r'tick_hwm=(\d\d):(\d\d):(\d\d)')

def tail_lines(path, n):
    """只读文件末尾 n 行，避免大日志整文件 read() 反复占用数 GB 内存。"""
    try:
        with open(path, 'rb') as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            block = 16 * 1024
            data = b''
            while end > 0 and data.count(b'\n') <= n:
                step = min(block, end)
                end -= step
                fh.seek(end)
                data = fh.read(step) + data
                block = min(block * 2, 1024 * 1024)
            return data.decode('utf-8', 'ignore').splitlines()[-n:]
    except OSError:
        return []

from app.persistence.snapshot_reader import MarketSnapshotReader
seg = os.getenv('MARKET_SNAPSHOT_SEGMENT', '/dev/shm/qsg_agg_step1_snapshot')
ctx = MarketSnapshotReader(seg)

def pids(pattern):
    return subprocess.run(['pgrep', '-f', pattern], capture_output=True, text=True).stdout.split()

def snapshot_sec():
    try:
        ns = ctx.market_time_ns() if callable(getattr(ctx, 'market_time_ns', None)) else ctx.market_time_ns
        return ns / 1e9
    except Exception:
        return None

def factor_sec():
    """因子链最后一条进度：优先 pos，退回 tick_hwm。"""
    for line in reversed(tail_lines(log_path, 400)):
        if '进度' not in line:
            continue
        clean = ansi.sub('', line)
        m = prog.search(clean) or hwm.search(clean)
        if m:
            h, mi, s = (int(x) for x in m.groups())
            return h * 3600 + mi * 60 + s
    return None

def hm(sec):
    return str(datetime.timedelta(seconds=int(sec))) if sec is not None else '-'

opened = False
t0 = time.time()
snap_frozen = False
print(f"   目标 {hm(target)}；列含义：快照=看板数据源，因子= scorer 输入")
while True:
    if not opened:
        opened = ctx.open()
    s = snapshot_sec()
    f = factor_sec()
    elapsed = time.time() - t0
    print(f"   [{time.strftime('%H:%M:%S')}] 快照 {hm(s):>8}  因子 {hm(f):>8}  "
          f"差 {(hm(abs(target - s)) if s else '-'):>8}  已用 {int(elapsed)}s", flush=True)
    if s is not None and s >= target and not snap_frozen:
        for p in pids('quote-inges[t]|bin/quote_liv[e]'):
            try: os.kill(int(p), signal.SIGSTOP)
            except ProcessLookupError: pass
        snap_frozen = True
        print(f"   → 快照段已到 {hm(s)}，冻结快照链", flush=True)
        # 同时冻住 app：否则它的 supervisor 会把已收尾的因子链重新拉起，
        # 段会被从 09:0x 重写一遍，定点就白做了。
        for p in pids('uvicor[n] app\\.main'):
            try: os.kill(int(p), signal.SIGSTOP)
            except ProcessLookupError: pass
        print("   → 同时冻结 app（防 supervisor 重新拉起因子链）", flush=True)
        # 快照/因子都定住了，直接结束监控（不必再等因子链进程消失）
        break
    if snap_frozen and not pids('qsg-signa[l]'):
        print("   → 因子链已按 --close-tick-time 自行收尾", flush=True)
        break
    if snap_frozen:
        # 快照已停，但因子链迟迟不退（老二进制/参数没生效）→ 兜底
        if elapsed > timeout / 2:
            for p in pids('qsg-signa[l]'):
                try: os.kill(int(p), signal.SIGSTOP)
                except ProcessLookupError: pass
            print("   ⚠ 因子链未自行退出，已兜底冻结", flush=True)
            break
    if elapsed > timeout:
        print("   ⚠ 监控超时", flush=True)
        break
    time.sleep(interval)
ctx.close()
PY
)

# ── 7. 校验 + 打印 249 参数 ──────────────────────────────────────────────────
step "7/7 校验落点，并打印 249 个参数（date=$DATE target=$TARGET_HMS）"
( cd "$SERVICE" && set -a && source .env.dev && set +a \
    && QSG_BACKEND_LOG="$BACKEND_LOG" "$PY" "$REPO_ROOT/scripts/_replay_report.py" \
        "$DATE" "$TARGET_SEC" "${SYMBOL:-}" )

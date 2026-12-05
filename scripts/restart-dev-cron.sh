#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# restart-dev-cron.sh · 供 crontab 调用（工作日 08:52）**强制重启** dev 环境
#
# 为什么需要它：
#   start-dev-cron.sh（09:02）是幂等的——7000/7001 在监听就跳过。而 7001 里的
#   行情三条链路只在**进程启动那一刻**解析交易日（app/quote/trade_calendar.py:
#   「跨日：本期不处理（Q5），判定按进程启动的那一刻缓存」），于是跨日后进程
#   还挂在昨天的 --date 上，永远不会自己切到今天。
#   本脚本执行「先停后起」，让 ingest 链路在 09:00 MDBX 门闩打开前重新解析交易日。
#
# 时序（工作日）：
#   08:52  本脚本：停 7000/7001/Runner → 起 → 后端 arm 当日 mdbx 门闩等待
#   09:00  quote-start.timer 起 quote.service，写入 /srv/quote/data/<today>/mdbx.dat
#   09:00+ 门闩打开，qsg-signal-live（因子宿主）以今天日期启动
#   09:02  start-dev-cron.sh 兜底（此时端口在监听 → 跳过）
#
# 用法：
#   scripts/restart-dev-cron.sh             # 先停后起
#   scripts/restart-dev-cron.sh --dry-run   # 只打印将停止的对象，不动进程
#   scripts/restart-dev-cron.sh --no-start  # 只停不启（排障用）
#
# 安装（已写入 crontab）：
#   52 8 * * 1-5 /home/liuhong/qbuild/Qsg_Monitor/scripts/restart-dev-cron.sh >> /home/liuhong/qbuild/Qsg_Monitor/logs/restart-dev-cron.log 2>&1
# 查看日志：
#   tail -f logs/restart-dev-cron.log   # 另有 logs/start-dev.out（start-dev.sh 的 stdout）
# 回滚：
#   crontab -e  # 删除带 [qsg-dev-restart] 标记的那一行；随后 09:02 的自启恢复原行为
# ─────────────────────────────────────────────────────────────────
set -uo pipefail

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export TZ="Asia/Shanghai"

REPO_ROOT="/home/liuhong/qbuild/Qsg_Monitor"
LOG_DIR="$REPO_ROOT/logs"
PORTS=(7000 7001)
STOP_TIMEOUT="${STOP_TIMEOUT:-20}"    # SIGTERM 后等待端口释放的秒数
KILL_TIMEOUT="${KILL_TIMEOUT:-10}"    # SIGKILL 后等待的秒数
START_TIMEOUT="${START_TIMEOUT:-120}" # 启动后等待端口就绪的秒数

DRY_RUN=0; DO_START=1
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --no-start) DO_START=0 ;;
        -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
        *) echo "未知参数: $arg" >&2; exit 64 ;;
    esac
done

mkdir -p "$LOG_DIR"
ts() { TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "[$(ts)] [restart] $*"; }
port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") >/dev/null 2>&1; }
any_port_open() { local p; for p in "${PORTS[@]}"; do port_open "$p" && return 0; done; return 1; }

# ── 要停的进程：全部用**锚定正则**，避免误伤命令行里带同样字样的 shell ──
# （start-dev.sh 里踩过：pgrep -f "app.runner.multi_main" 会把 bash -c 拉起的
#   外层 shell 一起匹配，导致误判「已有实例」）
PATTERNS=(
    '^[^ ]*/python[0-9.]* [^ ]*uvicorn app\.main:app '   # 后端 supervisor
    '^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$'   # 多模型打分 Runner
    '^[^ ]*/node [^ ]*next dev --port 7000'              # 前端 dev server
    '^npm run dev --port 7000'                           # 前端 npm 外壳
    '^(/[^ ]*/)?(qsg-signal-live)( |$)'  # 因子宿主（孤儿兜底）
)

# 端口占用者：精确到「谁在监听 7000/7001」，用于模式匹配漏网时兜底
# （不按 next-server 名字全量匹配——那会误杀其它项目的 next-server）
port_owner_pids() {
    local p
    for p in "${PORTS[@]}"; do
        ss -ltnpH "sport = :$p" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2
    done | sort -un
}

collect_pids() {
    local pat
    {
        for pat in "${PATTERNS[@]}"; do pgrep -f "$pat" 2>/dev/null; done
        port_owner_pids
    } | sort -un | while read -r pid; do
        [[ -z "$pid" ]] && continue
        [[ "$pid" == "$$" || "$pid" == "$PPID" ]] && continue
        # 只保留「命令行确实属于本仓库环境」的进程，双保险
        kill -0 "$pid" 2>/dev/null && echo "$pid"
    done
}

describe() {
    local pid=$1
    local cmd
    cmd=$(ps -o args= -p "$pid" 2>/dev/null | cut -c1-110)
    echo "    pid=$pid  $cmd"
}

# 组杀：start-dev.sh 由 setsid 拉起，后端/前端/Runner 同属一个 pgid，一次 TERM 全部收掉
group_pids_of() {
    ps -o pgid= -p "$1" 2>/dev/null | tr -d ' '
}

# ── 1) 停止 ───────────────────────────────────────────────────────
log "===== 开始：强制重启 dev 环境（7000/7001）====="
mapfile -t TARGETS < <(collect_pids)

if (( ${#TARGETS[@]} == 0 )); then
    log "未发现目标进程（7000/7001 未运行）"
else
    log "待停止进程 ${#TARGETS[@]} 个："
    for pid in "${TARGETS[@]}"; do describe "$pid"; done
fi

OWN_PGID=$(group_pids_of $$)
OWN_PGID="${OWN_PGID:-$$}"

if (( DRY_RUN )); then
    log "[dry-run] 将向上述进程及其进程组发送 SIGTERM，端口未释放则 SIGKILL"
    log "[dry-run] 之后执行: setsid nohup bash scripts/start-dev.sh"
    exit 0
fi

term_groups() {
    local pid g
    for pid in "${TARGETS[@]}"; do
        g=$(group_pids_of "$pid")
        [[ -z "$g" ]] && continue
        [[ "$g" == "$OWN_PGID" ]] && continue   # 绝不杀自己所在的进程组
        kill -TERM -"$g" 2>/dev/null && log "  SIGTERM 进程组 $g（因 pid=$pid）"
    done
}

term_pids() {
    local pid
    for pid in "${TARGETS[@]}"; do
        kill -TERM "$pid" 2>/dev/null && log "  SIGTERM pid=$pid"
    done
}

alive_any() {
    local pid
    for pid in "${TARGETS[@]}"; do kill -0 "$pid" 2>/dev/null && return 0; done
    return 1
}

term_groups
term_pids

# ── 2) 等端口释放，必要时升级到 SIGKILL ───────────────────────────
log "等待端口 7000/7001 释放（最多 ${STOP_TIMEOUT}s）..."
for (( i=1; i<=STOP_TIMEOUT; i++ )); do
    # 注意：bash 里 `A || B && C` 左结合，会变成 (A||B)&&C；必须写显式 if
    if ! alive_any && ! any_port_open; then break; fi
    sleep 1
done

if alive_any || any_port_open; then
    log "SIGTERM 未彻底停止，升级 SIGKILL"
    for pid in "${TARGETS[@]}"; do
        g=$(group_pids_of "$pid")
        [[ -n "$g" && "$g" != "$OWN_PGID" ]] && kill -KILL -"$g" 2>/dev/null
        kill -KILL "$pid" 2>/dev/null
    done
    for pid in $(port_owner_pids); do kill -KILL "$pid" 2>/dev/null; done
    for (( i=1; i<=KILL_TIMEOUT; i++ )); do
        if ! alive_any && ! any_port_open; then break; fi
        sleep 1
    done
fi

if any_port_open || alive_any; then
    log "❌ 停止失败：$(for p in "${PORTS[@]}"; do printf ':%s=%s ' "$p" "$(port_open "$p" && echo up || echo down)"; done)"
    for pid in $(collect_pids); do describe "$pid"; done
    exit 1
fi

# 共享内存段残留会让新 Runner 认为「已有实例」或读到昨天的槽位。
# 因此停完进程后先清一遍 /dev/shm（tmpfs = 内存，每轮重启会留下 512MB 因子段）：
# 只删「无进程持有且 PID 已死」的，运行中/别家的段一律跳过。
for p in "${PORTS[@]}"; do log "  :$p 已停止"; done
CLEAN_OUT="$(bash "$REPO_ROOT/scripts/cleanup-shm-segments.sh" 2>&1)"
[ -n "$CLEAN_OUT" ] && log "$CLEAN_OUT"

if (( DO_START == 0 )); then
    log "--no-start 指定，停在这里"
    exit 0
fi

# ── 3) 启动（交给 start-dev.sh，它自带 Runner 单实例保护）──────────
log "启动 7000 / 7001 / 多模型打分 Runner ..."
setsid nohup bash "$REPO_ROOT/scripts/start-dev.sh" \
    >> "$LOG_DIR/start-dev.out" 2>&1 < /dev/null &

for (( i=1; i<=START_TIMEOUT; i+=2 )); do
    port_open 7001 && port_open 7000 && break
    sleep 2
done

STATUS_7000=$(port_open 7000 && echo up || echo down)
STATUS_7001=$(port_open 7001 && echo up || echo down)
RUNNER=$(pgrep -f '^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$' >/dev/null 2>&1 && echo up || echo down)

log "启动后状态：:7000=$STATUS_7000  :7001=$STATUS_7001  runner=$RUNNER"
log "新进程："
ps -eo pid,lstart,args | grep -E 'uvicorn app\.main:app|next dev --port 7000|app\.runner\.multi_main' \
    | grep -v grep | sed 's/^/    /' | cut -c1-140

if [[ "$STATUS_7000" != up || "$STATUS_7001" != up ]]; then
    log "❌ 启动未就绪，见 $LOG_DIR/start-dev.out / backend-dev.log / frontend-dev.log"
    exit 2
fi

log "✅ 完成。后端将在 09:00 门闩打开后以**当天**日期拉起行情三条链路"
log "   （门闩日志关键字：'mdbx gate: 门闩打开' / '启动 qsg-signal-live mode=live'）"

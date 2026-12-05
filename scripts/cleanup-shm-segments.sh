#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# cleanup-shm-segments.sh · 清理 /dev/shm 下本仓库遗留的共享内存段
#
# 为什么需要它：
#   因子链每次启动都会新建 `/dev/shm/qsg_factors_<pid>_<ns>`（512 MB 槽位），
#   进程退出时**不 unlink**；`qsg_scores_v2` / `qsg_agg_step1`（→`shmem_*`）
#   同理。而 `/dev/shm` 是 tmpfs —— 直接算内存、不可回收。
#   重启脚本过去只 `rm -f` 几个写死文件名的段，PID 命名的段一律留着：
#   2026-12-04 一天里重启 8 次 → 残留 3.67 GB，`/dev/shm` 冲到 55%。
#
# 安全规则（宁可不删，不可误删）：
#   1. 只处理本仓库的命名：qsg_factors_* / qsg_scores_* / qsg_agg_* / shmem_*
#      （shmem_* 是 Rust 侧跨进程环，unique_id 记在 qsg_agg_step1 里）
#   2. 永不碰 qsg_trade_date / qsg_vp_*（正在被后端按运行期读取）
#   3. 段名或指针文件内容里带 PID 的，若该 PID 仍存活且 cmd 是本仓库进程 → 跳过
#   4. 任何进程 mmap 或 open 着该文件（扫 /proc/*/maps + /proc/*/fd）→ 跳过
#
# 用法：
#   scripts/cleanup-shm-segments.sh              # 清理
#   scripts/cleanup-shm-segments.sh --dry-run    # 只报告将删什么、能回收多少
#   scripts/cleanup-shm-segments.sh --quiet      # 只在真删了东西时输出
#
# 退出码恒为 0（供 set -e 的启动脚本直接调用）。
# ─────────────────────────────────────────────────────────────────
set -uo pipefail

SHM_DIR="${SHM_DIR:-/dev/shm}"
DRY_RUN=0
QUIET=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --quiet) QUIET=1 ;;
        -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
        *) echo "未知参数: $arg" >&2; exit 64 ;;
    esac
done

log() { (( QUIET )) || echo "[shm-clean] $*"; }

# 本仓库进程的 comm（用于「PID 仍存活」判定；不认识的一律当别人家的 → 跳过）
OUR_COMMS='qsg-signal-live|uvicorn|python|python3|multi_main'

pid_of_name() {
    # qsg_factors_81345_1796346064539781552 → 81345；取第一个 3~7 位纯数字段
    basename "$1" | awk -F_ '{for(i=1;i<=NF;i++) if ($i ~ /^[0-9]{3,7}$/) {print $i; exit}}'
}

pid_alive_ours() {
    local pid="$1"
    [[ -n "$pid" ]] || return 1
    [[ -d "/proc/$pid" ]] || return 1
    local cmd
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null)"
    local comm
    comm="$(cat "/proc/$pid/comm" 2>/dev/null)"
    [[ -n "$cmd$comm" ]] || return 1
    [[ "$comm" =~ ^($OUR_COMMS)$ ]] && return 0
    [[ "$cmd" =~ ($OUR_COMMS) ]] && return 0
    return 1
}

# 指针文件（<256B，内容形如 `/qsg_factors_<pid>_<ns>` 或 `/shmem_XXX`）→ 解析出目标段路径。
target_of_pointer() {
    local f="$1" raw
    [[ -f "$f" ]] || { echo ""; return; }
    [[ "$(stat -c %s "$f" 2>/dev/null || echo 999)" -lt 256 ]] || { echo ""; return; }
    raw="$(head -c 256 "$f" 2>/dev/null | tr -d '\0\n\r')"
    [[ "$raw" == /* ]] || { echo ""; return; }
    case "$raw" in
        /dev/shm/*) echo "$raw" ;;
        *)          echo "/dev/shm$raw" ;;
    esac
}

# ── 一次性收集「所有进程正在使用」的 /dev/shm 路径 ─────────────────
declare -A IN_USE=()
while IFS= read -r p; do
    [[ -n "$p" ]] && IN_USE["$p"]=1
done < <(
    {
        # mmap（含 mmap'ed 段：删文件本身无害，但会让持有者失去唯一路径，故跳过）
        awk '{print $NF}' /proc/[0-9]*/maps 2>/dev/null
        # open fd
        readlink -f /proc/[0-9]*/fd/* 2>/dev/null
    } | grep '^/dev/shm/' | sort -u
)

freed_mb=0
deleted=0
skipped=0

for f in "$SHM_DIR"/qsg_factors_* "$SHM_DIR"/qsg_scores_* \
         "$SHM_DIR"/qsg_agg_step1 "$SHM_DIR"/qsg_agg_step1_snapshot \
         "$SHM_DIR"/shmem_*; do
    [[ -e "$f" ]] || continue
    name="$(basename "$f")"
    case "$name" in
        qsg_trade_date|qsg_vp_*)      # 运行期活文件，永不删
            continue ;;
        *.status.json)                # Runner 每轮重写；仅在 Runner 未运行时清（避误删活文件）
            pgrep -f 'python[0-9.]* -m app\.runner\.multi_main' >/dev/null 2>&1 && continue ;;
    esac
    if [[ -n "${IN_USE[$f]:-}" ]]; then
        skipped=$((skipped + 1)); continue
    fi
    # 指针文件：目标段还在用 → 指针也不能删（后端可能每轮重新解析指针）
    target="$(target_of_pointer "$f")"
    if [[ -n "$target" && -n "${IN_USE[$target]:-}" ]]; then
        skipped=$((skipped + 1)); continue
    fi
    pid="$(pid_of_name "$f")"
    [[ -z "$pid" && -n "$target" ]] && pid="$(pid_of_name "$target")"
    if pid_alive_ours "$pid"; then
        skipped=$((skipped + 1)); continue
    fi

    mb="$(du -m "$f" 2>/dev/null | cut -f1)"
    mb="${mb:-0}"
    if (( DRY_RUN )); then
        log "[dry-run] 可删 ${mb}MB  $name"
    else
        rm -f -- "$f" 2>/dev/null || { skipped=$((skipped + 1)); continue; }
        log "删除 ${mb}MB  $name"
    fi
    freed_mb=$((freed_mb + mb)); deleted=$((deleted + 1))
done

if (( DRY_RUN )); then
    log "[dry-run] 合计可回收 ${freed_mb}MB（${deleted} 个），在用/跳过 ${skipped} 个"
else
    if (( deleted > 0 )); then
        log "回收 ${freed_mb}MB（${deleted} 个已删，跳过 ${skipped} 个在用/活文件）"
    else
        log "无需清理（跳过 ${skipped} 个在用段）"
    fi
fi
exit 0

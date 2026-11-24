#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# update-events-cron.sh · 事件库（event-stocks-3d）增量更新，供 crontab 调用
#
# 链路：git pull event-stocks-3d → tools/import_event_stocks.py
#       → /nas/event-stocks-cj/events.db（看板 reason/news/概念兜底的数据源）
#
# 与手工跑的区别：
#   - 显式设置 PATH/TZ（cron 默认 PATH 只有 /usr/bin:/bin）
#   - flock 防重入：上一轮没跑完就跳过本轮
#   - git pull 失败不致命：退回本地已有 CSV 继续导入
#   - 日志追加到 logs/update-events.log，超过 5MB 自动轮转一份
#
# 安装（工作日 09:00–18:00 每 30 分钟，共 19 次/日）：
#   bash scripts/update-events-cron.sh --install
# 查看：
#   crontab -l | grep qsg-events-sync
#   tail -f logs/update-events.log
# 回滚：
#   crontab -e   # 删掉带 [qsg-events-sync] 的两行
#
# 可用环境变量：
#   QSG_EVENT_SRC  上游 git clone 路径（默认 /home/liuhong/qbuild/event-stocks-3d）
#   EVENTS_DB      目标 SQLite（默认 /nas/event-stocks-cj/events.db）
# ─────────────────────────────────────────────────────────────────
set -uo pipefail

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export TZ="Asia/Shanghai"
export LANG="C.UTF-8"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EVENT_SRC="${QSG_EVENT_SRC:-/home/liuhong/qbuild/event-stocks-3d}"
EVENTS_DB="${EVENTS_DB:-/nas/event-stocks-cj/events.db}"
PY="$REPO_ROOT/service/.venv/bin/python"
LOG_DIR="$REPO_ROOT/logs"
LOG="$LOG_DIR/update-events.log"
CRON_LOG="$LOG_DIR/update-events.cron.log"
LOCK="$LOG_DIR/.update-events.lock"

ts() { TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M:%S'; }

mkdir -p "$LOG_DIR"

# ── 安装 crontab 条目 ────────────────────────────────────────────
if [[ "${1:-}" == "--install" ]]; then
    SELF="$(readlink -f "${BASH_SOURCE[0]}")"
    # 09:00–17:30 每 30 分钟；18:00 补一次（cron 表达不了「到 18:00 为止」的单行）
    ENTRY_HEAD="0,30 9-17 * * 1-5 $SELF >> $CRON_LOG 2>&1"
    ENTRY_TAIL="0 18 * * 1-5 $SELF >> $CRON_LOG 2>&1"

    echo "准备添加以下 crontab 条目："
    echo "  # [qsg-events-sync] 工作日 09:00-18:00 每 30 分钟更新事件库"
    echo "  $ENTRY_HEAD"
    echo "  $ENTRY_TAIL"
    echo ""

    (
        crontab -l 2>/dev/null | grep -v "qsg-events-sync" | grep -vF "$SELF" || true
        echo "# [qsg-events-sync] 工作日 09:00-18:00 每 30 分钟更新事件库"
        echo "$ENTRY_HEAD"
        echo "$ENTRY_TAIL"
    ) | crontab -

    echo "✓ 已安装。当前 crontab："
    crontab -l | sed 's/^/  /'
    exit 0
fi

# ── 防重入 ───────────────────────────────────────────────────────
exec 9>"$LOCK"
if ! flock -n 9; then
    echo "[$(ts)] 跳过：上一轮仍在运行" >> "$LOG"
    exit 0
fi

# ── 日志轮转（保留一份历史）─────────────────────────────────────
if [[ -f "$LOG" ]] && (( $(stat -c %s "$LOG") > 5 * 1024 * 1024 )); then
    mv -f "$LOG" "$LOG.1"
fi

run() {
    echo "[$(ts)] ===== 开始 ====="

    if [[ ! -d "$EVENT_SRC/.git" ]]; then
        echo "[$(ts)] 错误：数据源不是 git 仓库：$EVENT_SRC（用 QSG_EVENT_SRC 指定）"
        return 1
    fi
    if [[ ! -x "$PY" ]]; then
        echo "[$(ts)] 错误：找不到 python：$PY"
        return 1
    fi
    mkdir -p "$(dirname "$EVENTS_DB")" 2>/dev/null || true

    # 1) 拉上游；失败则用本地已有 CSV 继续（导入脚本自身跳过 pull）
    local pull_args=()
    if git -C "$EVENT_SRC" pull --ff-only --quiet 2>&1; then
        echo "[$(ts)] git pull ok：$(git -C "$EVENT_SRC" log -1 --format='%h %s' 2>/dev/null)"
        pull_args=(--no-pull)
    else
        echo "[$(ts)] 警告：git pull 失败，改用本地已有 CSV 继续导入"
        pull_args=(--no-pull)
    fi

    # 2) 增量导入（INSERT OR IGNORE，重复跑不会重复写）
    "$PY" "$REPO_ROOT/tools/import_event_stocks.py" \
        "${pull_args[@]}" --repo "$EVENT_SRC" --db "$EVENTS_DB"
    local rc=$?

    echo "[$(ts)] 退出码=$rc 结束"
    return $rc
}

run >> "$LOG" 2>&1

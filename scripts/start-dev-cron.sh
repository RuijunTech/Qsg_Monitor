#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# start-dev-cron.sh · 供 crontab 调用（工作日 09:02）拉起 dev 环境
#
# ⚠️ 本脚本是**幂等自启**（端口在监听就跳过），不做重启。真正的每日重启由
#    scripts/restart-dev-cron.sh（工作日 08:52）负责——因为 7001 里的行情链路只在
#    进程启动那一刻解析交易日（trade_calendar.py「跨日：本期不处理」）。
#    这里保留 09:02 作为「08:52 那次没起来」时的兜底。
#
# 启动内容（复用 scripts/start-dev.sh）：
#   - 后端 API      :7001
#   - 前端页面      :7000
#   - 多模型打分 Runner（app.runner.multi_main，写 /dev/shm/qsg_scores_v2）
#
# 与手工 `bash scripts/start-dev.sh` 的区别：
#   - 显式设置 PATH/TZ（cron 默认 PATH 只有 /usr/bin:/bin，且不含 /usr/sbin）
#   - 幂等：7000/7001 都在监听就跳过；只在「打分 Runner 挂了」时单独补拉
#     端口探测用 bash 内建 /dev/tcp，不依赖 ss/netstat/lsof 是否在 cron PATH 里
#   - 用 setsid + nohup 脱离 cron 会话，cron 任务本身立即返回
#
# 安装（已写入 crontab）：
#   2 9 * * 1-5 /home/liuhong/qbuild/Qsg_Monitor/scripts/start-dev-cron.sh >> /home/liuhong/qbuild/Qsg_Monitor/logs/start-dev-cron.log 2>&1
# 查看日志：
#   tail -f logs/start-dev-cron.log
# 回滚：
#   crontab -e  # 删除带 [qsg-dev-autostart] 标记的那一行
# ─────────────────────────────────────────────────────────────────
set -uo pipefail

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export TZ="Asia/Shanghai"

REPO_ROOT="/home/liuhong/qbuild/Qsg_Monitor"
LOG_DIR="$REPO_ROOT/logs"
mkdir -p "$LOG_DIR"

ts() { TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M:%S'; }

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") >/dev/null 2>&1; }

runner_alive() { pgrep -f "app.runner.multi_main" >/dev/null 2>&1; }

echo "[$(ts)] [cron] 检查 dev 环境状态 ..."

BACKEND_UP=0; FRONTEND_UP=0
port_open 7001 && BACKEND_UP=1
port_open 7000 && FRONTEND_UP=1
echo "[$(ts)] [cron] :7000=$FRONTEND_UP :7001=$BACKEND_UP runner=$(runner_alive && echo up || echo down)"

# ── 1) 前后端都在：只在 Runner 缺失时补拉 ────────────────────────
if [[ "$BACKEND_UP" == 1 && "$FRONTEND_UP" == 1 ]]; then
    if runner_alive; then
        echo "[$(ts)] [cron] 跳过：7000/7001 与打分 Runner 均在运行"
        exit 0
    fi
    echo "[$(ts)] [cron] 7000/7001 在跑但打分 Runner 缺失，单独补拉 ..."
    cd "$REPO_ROOT/service" || exit 1
    QSG_MODELS_ROOT="${QSG_MODELS_ROOT:-$REPO_ROOT/service/models}" \
        setsid nohup .venv/bin/python -m app.runner.multi_main \
        >> "$LOG_DIR/multi-runner.log" 2>&1 < /dev/null &
    sleep 3
    runner_alive && echo "[$(ts)] [cron] Runner 已启动" || echo "[$(ts)] [cron] Runner 启动失败，看 $LOG_DIR/multi-runner.log"
    exit 0
fi

# ── 2) 有缺失：整体拉起（start-dev.sh 自带 Runner 单实例保护）────
echo "[$(ts)] [cron] 启动 7000 / 7001 / 多模型打分 Runner ..."
cd "$REPO_ROOT" || exit 1

setsid nohup bash "$REPO_ROOT/scripts/start-dev.sh" \
    >> "$LOG_DIR/start-dev.out" 2>&1 < /dev/null &
sleep 8

echo "[$(ts)] [cron] 启动后状态："
echo "  :7000=$(port_open 7000 && echo up || echo down)  :7001=$(port_open 7001 && echo up || echo down)  runner=$(runner_alive && echo up || echo down)"
echo "  详情见 $LOG_DIR/backend-dev.log / frontend-dev.log / multi-runner.log"

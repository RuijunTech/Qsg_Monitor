#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# qsg-service.sh - Qsg_Monitor 服务管理工具
# 
# 用法：
#   ./qsg-service.sh status              # 查看所有服务状态
#   ./qsg-service.sh start main          # 启动 main 环境
#   ./qsg-service.sh start dev           # 启动 dev 环境
#   ./qsg-service.sh stop main           # 停止 main 环境
#   ./qsg-service.sh stop dev            # 停止 dev 环境
#   ./qsg-service.sh restart main        # 重启 main 环境
#   ./qsg-service.sh logs main backend   # 查看 main 后端日志
#   ./qsg-service.sh logs dev frontend   # 查看 dev 前端日志
# ═══════════════════════════════════════════════════════════════════

set -euo pipefail

# 配置
MAIN_DIR="/home/huajun/ai_projects/Qsg_Monitor-main"
DEV_DIR="/home/huajun/ai_projects/Qsg_Monitor"
LOG_DIR="/nas/qsg_monitor/logs"

# 颜色
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# 函数：打印带颜色的消息
info() { echo -e "${BLUE}▶${NC} $*"; }
success() { echo -e "${GREEN}✓${NC} $*"; }
error() { echo -e "${RED}✗${NC} $*" >&2; }
warn() { echo -e "${YELLOW}⚠${NC} $*"; }

# 函数：检查服务状态
check_service() {
    local env=$1
    local service=$2
    
    if systemctl --user is-active --quiet "qsg-${env}-${service}" 2>/dev/null; then
        echo "running"
    else
        echo "stopped"
    fi
}

# 函数：获取服务 PID
get_service_pid() {
    local env=$1
    local service=$2
    
    systemctl --user show "qsg-${env}-${service}" --property=MainPID 2>/dev/null | cut -d= -f2
}

# 函数：显示状态
show_status() {
    echo ""
    echo "════════════════════════════════════════════════════════════"
    echo "  Qsg_Monitor 服务状态"
    echo "════════════════════════════════════════════════════════════"
    echo ""
    
    # Main 环境
    echo "【Main 环境】(生产)"
    echo "  Worktree: $MAIN_DIR"
    echo "  端口: 后端 8010, 前端 3000"
    echo ""
    
    local main_backend_status=$(check_service "main" "backend")
    local main_frontend_status=$(check_service "main" "frontend")
    
    if [[ "$main_backend_status" == "running" ]]; then
        local pid=$(get_service_pid "main" "backend")
        echo -e "  后端:  ${GREEN}●${NC} Running (PID $pid)"
        echo "         http://localhost:8010"
        echo "         http://39.101.1.234:8010"
    else
        echo -e "  后端:  ${RED}●${NC} Stopped"
    fi
    
    if [[ "$main_frontend_status" == "running" ]]; then
        local pid=$(get_service_pid "main" "frontend")
        echo -e "  前端:  ${GREEN}●${NC} Running (PID $pid)"
        echo "         http://localhost:3000"
        echo "         http://39.101.1.234:3000"
    else
        echo -e "  前端:  ${RED}●${NC} Stopped"
    fi
    
    echo ""
    
    # Dev 环境
    echo "【Dev 环境】(开发/测试)"
    echo "  Worktree: $DEV_DIR"
    echo "  端口: 后端 8001, 前端 3001"
    echo ""
    
    local dev_backend_status=$(check_service "dev" "backend")
    local dev_frontend_status=$(check_service "dev" "frontend")
    
    if [[ "$dev_backend_status" == "running" ]]; then
        local pid=$(get_service_pid "dev" "backend")
        echo -e "  后端:  ${GREEN}●${NC} Running (PID $pid)"
        echo "         http://localhost:8001"
    else
        echo -e "  后端:  ${RED}●${NC} Stopped"
    fi
    
    if [[ "$dev_frontend_status" == "running" ]]; then
        local pid=$(get_service_pid "dev" "frontend")
        echo -e "  前端:  ${GREEN}●${NC} Running (PID $pid)"
        echo "         http://localhost:3001"
        echo "         http://39.101.1.234:3001"
    else
        echo -e "  前端:  ${RED}●${NC} Stopped"
    fi
    
    echo ""
    echo "════════════════════════════════════════════════════════════"
}

# 函数：启动服务
start_service() {
    local env=$1
    
    info "启动 $env 环境..."
    
    # 检查 systemd 服务是否存在
    if ! systemctl --user list-unit-files | grep -q "qsg-${env}-backend"; then
        error "$env 环境的 systemd 服务未配置"
        warn "请先运行: ./qsg-service.sh setup $env"
        exit 1
    fi
    
    systemctl --user start "qsg-${env}-backend" "qsg-${env}-frontend"
    sleep 2
    
    success "$env 环境已启动"
    show_status
}

# 函数：停止服务
stop_service() {
    local env=$1
    
    info "停止 $env 环境..."
    systemctl --user stop "qsg-${env}-backend" "qsg-${env}-frontend" 2>/dev/null || true
    success "$env 环境已停止"
}

# 函数：重启服务
restart_service() {
    local env=$1
    
    info "重启 $env 环境..."
    systemctl --user restart "qsg-${env}-backend" "qsg-${env}-frontend"
    sleep 2
    
    success "$env 环境已重启"
    show_status
}

# 函数：查看日志
view_logs() {
    local env=$1
    local service=$2
    local lines=${3:-50}
    
    local logfile="$LOG_DIR/${service}-${env}.log"
    
    if [[ ! -f "$logfile" ]]; then
        error "日志文件不存在: $logfile"
        exit 1
    fi
    
    info "查看 $env 环境 $service 日志 (最后 $lines 行):"
    echo ""
    tail -n "$lines" "$logfile"
}

# 函数：设置 systemd 服务
setup_systemd() {
    local env=$1
    
    if [[ "$env" == "main" ]]; then
        local worktree="$MAIN_DIR"
        local backend_port=8010
        local frontend_port=3000
        local api_base="http://39.101.1.234:8010"
    elif [[ "$env" == "dev" ]]; then
        local worktree="$DEV_DIR"
        local backend_port=8001
        local frontend_port=3001
        local api_base="http://39.101.1.234:8001"
    else
        error "未知环境: $env"
        exit 1
    fi
    
    info "配置 $env 环境的 systemd 服务..."
    
    mkdir -p ~/.config/systemd/user
    
    # 后端服务
    cat > ~/.config/systemd/user/qsg-${env}-backend.service <<EOF
[Unit]
Description=Qsg_Monitor ${env} backend (uvicorn :${backend_port})
After=network.target

[Service]
Type=simple
WorkingDirectory=${worktree}/service
Environment=PORT=${backend_port}
Environment=NODE_ENV=production
ExecStart=${worktree}/service/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${backend_port}
Restart=always
RestartSec=5
StandardOutput=append:${LOG_DIR}/backend-${env}.log
StandardError=append:${LOG_DIR}/backend-${env}.log

[Install]
WantedBy=default.target
EOF
    
    # 前端服务
    cat > ~/.config/systemd/user/qsg-${env}-frontend.service <<EOF
[Unit]
Description=Qsg_Monitor ${env} frontend (next start :${frontend_port})
After=network.target

[Service]
Type=simple
WorkingDirectory=${worktree}/frontend
Environment=PORT=${frontend_port}
Environment=NODE_ENV=production
Environment=NEXT_PUBLIC_API_BASE=${api_base}
ExecStart=/usr/bin/npm start
Restart=always
RestartSec=5
StandardOutput=append:${LOG_DIR}/frontend-${env}.log
StandardError=append:${LOG_DIR}/frontend-${env}.log

[Install]
WantedBy=default.target
EOF
    
    systemctl --user daemon-reload
    systemctl --user enable "qsg-${env}-backend" "qsg-${env}-frontend"
    
    success "$env 环境的 systemd 服务已配置"
    info "启动服务: ./qsg-service.sh start $env"
}

# 主逻辑
case "${1:-}" in
    status)
        show_status
        ;;
    start)
        if [[ -z "${2:-}" ]]; then
            error "用法: $0 start <main|dev>"
            exit 1
        fi
        start_service "$2"
        ;;
    stop)
        if [[ -z "${2:-}" ]]; then
            error "用法: $0 stop <main|dev>"
            exit 1
        fi
        stop_service "$2"
        ;;
    restart)
        if [[ -z "${2:-}" ]]; then
            error "用法: $0 restart <main|dev>"
            exit 1
        fi
        restart_service "$2"
        ;;
    logs)
        if [[ -z "${2:-}" || -z "${3:-}" ]]; then
            error "用法: $0 logs <main|dev> <backend|frontend> [行数]"
            exit 1
        fi
        view_logs "$2" "$3" "${4:-50}"
        ;;
    setup)
        if [[ -z "${2:-}" ]]; then
            error "用法: $0 setup <main|dev>"
            exit 1
        fi
        setup_systemd "$2"
        ;;
    *)
        echo "Qsg_Monitor 服务管理工具"
        echo ""
        echo "用法:"
        echo "  $0 status                      查看所有服务状态"
        echo "  $0 start <main|dev>            启动指定环境"
        echo "  $0 stop <main|dev>             停止指定环境"
        echo "  $0 restart <main|dev>          重启指定环境"
        echo "  $0 logs <env> <service> [行数] 查看日志"
        echo "  $0 setup <main|dev>            配置 systemd 服务"
        echo ""
        echo "示例:"
        echo "  $0 status"
        echo "  $0 start dev"
        echo "  $0 logs main backend 100"
        exit 1
        ;;
esac

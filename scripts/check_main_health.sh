#!/bin/bash
# Qsg_Monitor Main 环境快速健康检查脚本
# 用途：明天运维时快速检查系统状态

set -e

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

echo -e "${BLUE}════════════════════════════════════════════════════════════${NC}"
echo -e "${BLUE}   Qsg_Monitor Main 环境健康检查${NC}"
echo -e "${BLUE}════════════════════════════════════════════════════════════${NC}"
echo ""

# 1. 服务状态检查
echo -e "${BLUE}[1/6] 服务状态检查${NC}"
echo "----------------------------------------"

backend_status=$(systemctl --user is-active qsg-main-backend.service 2>/dev/null || echo "unknown")
frontend_status=$(systemctl --user is-active qsg-main-frontend.service 2>/dev/null || echo "unknown")

if [[ "$backend_status" == "active" ]]; then
    echo -e "后端服务: ${GREEN}✓ Running${NC}"
else
    echo -e "后端服务: ${RED}✗ $backend_status${NC}"
fi

if [[ "$frontend_status" == "active" ]]; then
    echo -e "前端服务: ${GREEN}✓ Running${NC}"
else
    echo -e "前端服务: ${RED}✗ $frontend_status${NC}"
fi
echo ""

# 2. 健康检查 API
echo -e "${BLUE}[2/6] 系统健康状态${NC}"
echo "----------------------------------------"

health_response=$(curl -s http://localhost:8010/system/health 2>/dev/null || echo '{"overall":"error"}')
overall=$(echo "$health_response" | jq -r .overall 2>/dev/null || echo "error")

case "$overall" in
    "healthy")
        echo -e "整体状态: ${GREEN}✓ Healthy${NC}"
        ;;
    "degraded")
        echo -e "整体状态: ${YELLOW}⚠ Degraded${NC}"
        ;;
    "error")
        echo -e "整体状态: ${RED}✗ Error${NC}"
        ;;
    *)
        echo -e "整体状态: ${RED}✗ Unknown${NC}"
        ;;
esac

# 显示各组件状态
echo ""
echo "组件状态:"
echo "$health_response" | jq -r '.checks[] | "  - \(.component): \(.status)"' 2>/dev/null || echo "  无法获取组件状态"
echo ""

# 3. 内存使用
echo -e "${BLUE}[3/6] 内存使用${NC}"
echo "----------------------------------------"

memory_mb=$(echo "$health_response" | jq -r '.checks[] | select(.component=="memory") | .details.rss_mb' 2>/dev/null || echo "N/A")
memory_status=$(echo "$health_response" | jq -r '.checks[] | select(.component=="memory") | .status' 2>/dev/null || echo "unknown")

if [[ "$memory_status" == "healthy" ]]; then
    echo -e "内存使用: ${GREEN}${memory_mb} MB${NC}"
elif [[ "$memory_status" == "degraded" ]]; then
    echo -e "内存使用: ${YELLOW}${memory_mb} MB (警告)${NC}"
else
    echo -e "内存使用: ${RED}${memory_mb} MB (超限)${NC}"
fi
echo ""

# 4. Bar 聚合器状态
echo -e "${BLUE}[4/6] K线聚合器${NC}"
echo "----------------------------------------"

dropped=$(echo "$health_response" | jq -r '.checks[] | select(.component=="bar_aggregator") | .details.dropped_count' 2>/dev/null || echo "N/A")
processed=$(echo "$health_response" | jq -r '.checks[] | select(.component=="bar_aggregator") | .details.processed_count' 2>/dev/null || echo "N/A")
queue_size=$(echo "$health_response" | jq -r '.checks[] | select(.component=="bar_aggregator") | .details.queue_size' 2>/dev/null || echo "N/A")

echo "  处理数: $processed"
echo "  丢弃数: $dropped"
echo "  队列: $queue_size"

if [[ "$dropped" != "N/A" ]] && [[ "$dropped" -gt 100 ]]; then
    echo -e "  ${YELLOW}⚠ 丢弃数过高！${NC}"
fi
echo ""

# 5. 市场数据
echo -e "${BLUE}[5/6] 市场数据${NC}"
echo "----------------------------------------"

snapshot_count=$(curl -s http://localhost:8010/market/snapshot 2>/dev/null | jq -r '.stocks | length' 2>/dev/null || echo "N/A")

if [[ "$snapshot_count" != "N/A" ]] && [[ "$snapshot_count" -gt 4000 ]]; then
    echo -e "快照数量: ${GREEN}$snapshot_count${NC}"
elif [[ "$snapshot_count" != "N/A" ]] && [[ "$snapshot_count" -gt 100 ]]; then
    echo -e "快照数量: ${YELLOW}$snapshot_count (偏低)${NC}"
else
    echo -e "快照数量: ${RED}$snapshot_count (异常)${NC}"
fi
echo ""

# 6. 最近错误日志
echo -e "${BLUE}[6/6] 最近错误（后5条）${NC}"
echo "----------------------------------------"

if [[ -f /nas/qsg_monitor/logs/backend-main.log ]]; then
    grep -i "error\|exception\|failed" /nas/qsg_monitor/logs/backend-main.log | tail -5 || echo "  无最近错误"
else
    echo "  日志文件不存在"
fi
echo ""

# 总结
echo -e "${BLUE}════════════════════════════════════════════════════════════${NC}"
echo -e "${BLUE}   检查完成${NC}"
echo -e "${BLUE}════════════════════════════════════════════════════════════${NC}"
echo ""

# 快速操作提示
echo -e "${YELLOW}快速操作:${NC}"
echo "  查看完整健康状态: curl http://localhost:8010/system/health | jq ."
echo "  查看实时日志: tail -f /nas/qsg_monitor/logs/backend-main.log"
echo "  重启后端: systemctl --user restart qsg-main-backend.service"
echo "  重启前端: systemctl --user restart qsg-main-frontend.service"
echo "  使用脚本: cd /home/huajun/ai_projects/Qsg_Monitor/scripts && ./qsg-service.sh"
echo ""

# 返回状态码
if [[ "$overall" == "healthy" ]]; then
    exit 0
elif [[ "$overall" == "degraded" ]]; then
    exit 1
else
    exit 2
fi

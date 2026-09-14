#!/bin/bash
# 数据流完整性检查脚本
# 用于快速验证实时/回放数据源状态

set -e

echo "============================================================"
echo "🔍 Qsg_Monitor 数据流检查"
echo "============================================================"
echo ""

# 颜色定义
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# 1. 检查行情模式
echo "1️⃣  行情模式"
echo "------------------------------------------------------------"
MODE_INFO=$(curl -s http://localhost:8001/quote/mode 2>/dev/null || echo '{"mode":"unknown"}')
MODE=$(echo "$MODE_INFO" | jq -r '.mode')
LATEST=$(echo "$MODE_INFO" | jq -r '.latest_tick_time')
RUNNING=$(echo "$MODE_INFO" | jq -r '.running')

if [ "$MODE" = "live" ]; then
    echo -e "${GREEN}✅ 模式: live（实时）${NC}"
elif [ "$MODE" = "replay" ]; then
    echo -e "${YELLOW}⚠️  模式: replay（回放）${NC}"
else
    echo -e "${RED}❌ 模式: $MODE（未知）${NC}"
fi

echo "   最新 tick: $LATEST"
echo "   运行状态: $RUNNING"
echo ""

# 2. 检查实时端口（51567）
echo "2️⃣  实时数据端口（127.0.0.1:51567）"
echo "------------------------------------------------------------"
if timeout 2 nc -zv 127.0.0.1 51567 2>&1 | grep -q "succeeded\|Connected"; then
    echo -e "${GREEN}✅ 端口连接成功${NC}"
    
    # 尝试获取一个 tick 样本
    echo "   采集样本数据（5秒）..."
    SAMPLE=$(timeout 5 nc 127.0.0.1 51567 2>/dev/null | grep '"type":"tick"' | head -1 || echo "")
    
    if [ -n "$SAMPLE" ]; then
        echo -e "${GREEN}✅ 收到 tick 数据${NC}"
        echo "   样本（前200字符）:"
        echo "   $(echo "$SAMPLE" | cut -c1-200)..."
        
        # 检查关键字段
        echo ""
        echo "   关键字段检查:"
        echo "$SAMPLE" | jq '{code, time, price, bidP1, bidV1, askP1, askV1, bid_p1, bid_v1, ask_p1, ask_v1}' 2>/dev/null || echo "   ⚠️  JSON 解析失败"
    else
        echo -e "${YELLOW}⚠️  5秒内未收到 tick 数据（可能是非交易时段）${NC}"
    fi
else
    echo -e "${RED}❌ 端口连接失败${NC}"
    echo "   可能原因："
    echo "   - mdbx 推送服务未启动"
    echo "   - 端口配置错误"
    echo "   - 防火墙阻止"
fi
echo ""

# 3. 检查市场快照中的 bid/ask 数据
echo "3️⃣  市场快照 bid/ask 数据"
echo "------------------------------------------------------------"
SNAPSHOT=$(curl -s http://localhost:8001/market/stocks 2>/dev/null || echo '{"stocks":[]}')
STOCK_COUNT=$(echo "$SNAPSHOT" | jq '.stocks | length')

if [ "$STOCK_COUNT" -gt 0 ]; then
    echo "   股票总数: $STOCK_COUNT"
    
    # 检查前3只股票的 bid/ask
    echo "   前3只股票的 bid/ask:"
    echo "$SNAPSHOT" | jq -r '.stocks[0:3] | .[] | "   \(.code) \(.name): bid=\(.bid_p1) (\(.bid_v1)), ask=\(.ask_p1) (\(.ask_v1))"'
    
    # 统计有多少股票有 bid/ask 数据
    HAS_BID=$(echo "$SNAPSHOT" | jq '[.stocks[] | select(.bid_p1 > 0 or .ask_p1 > 0)] | length')
    
    echo ""
    if [ "$HAS_BID" -eq 0 ]; then
        echo -e "${RED}❌ 所有股票的 bid/ask 都是 0！${NC}"
        echo "   问题：实时数据源未正确解析 bid/ask 字段"
    elif [ "$HAS_BID" -lt "$((STOCK_COUNT / 2))" ]; then
        echo -e "${YELLOW}⚠️  只有 $HAS_BID/$STOCK_COUNT 只股票有 bid/ask 数据${NC}"
    else
        echo -e "${GREEN}✅ $HAS_BID/$STOCK_COUNT 只股票有 bid/ask 数据${NC}"
    fi
else
    echo -e "${RED}❌ 市场快照为空${NC}"
fi
echo ""

# 4. 检查回放数据源（如果在回放模式）
if [ "$MODE" = "replay" ]; then
    echo "4️⃣  回放数据源"
    echo "------------------------------------------------------------"
    CSV_PATH=$(echo "$MODE_INFO" | jq -r '.csv_path')
    DATE=$(echo "$MODE_INFO" | jq -r '.date')
    
    if [ -f "$CSV_PATH" ]; then
        echo -e "${GREEN}✅ CSV 文件存在: $CSV_PATH${NC}"
        
        # 检查文件大小
        FILE_SIZE=$(du -h "$CSV_PATH" | cut -f1)
        LINE_COUNT=$(wc -l < "$CSV_PATH")
        echo "   文件大小: $FILE_SIZE"
        echo "   行数: $LINE_COUNT"
        
        # 检查表头
        echo "   表头字段:"
        head -1 "$CSV_PATH" | tr ',' '\n' | nl
        
        # 检查是否有 bid/ask 字段
        if head -1 "$CSV_PATH" | grep -q "bid_p1"; then
            echo -e "${GREEN}✅ 包含 bid_p1 字段${NC}"
        else
            echo -e "${RED}❌ 缺少 bid_p1 字段${NC}"
        fi
    else
        echo -e "${RED}❌ CSV 文件不存在: $CSV_PATH${NC}"
    fi
    echo ""
fi

# 5. 检查封板状态推算（涨停股票）
echo "5️⃣  封板状态推算"
echo "------------------------------------------------------------"
LIMIT_UP=$(echo "$SNAPSHOT" | jq '[.stocks[] | select(.pct_chg >= 9.9)] | length')

if [ "$LIMIT_UP" -gt 0 ]; then
    echo "   涨停股票数: $LIMIT_UP"
    echo "   涨停股票封板状态:"
    
    echo "$SNAPSHOT" | jq -r '.stocks[] | select(.pct_chg >= 9.9) | "\(.code) \(.name): 封板=\(if .bid_p1 >= .upper_limit * 0.999 then "✅ 封住" else "⚠️  未封或开板" end)"' | head -5
    
    # 检查是否能推算封板状态
    CAN_CALC=$(echo "$SNAPSHOT" | jq '[.stocks[] | select(.pct_chg >= 9.9 and (.bid_p1 > 0 or .ask_p1 > 0))] | length')
    
    if [ "$CAN_CALC" -eq 0 ]; then
        echo ""
        echo -e "${RED}❌ 无法推算封板状态（缺少 bid/ask 数据）${NC}"
    else
        echo ""
        echo -e "${GREEN}✅ 可以推算封板状态${NC}"
    fi
else
    echo "   当前无涨停股票"
fi
echo ""

# 6. 健康检查
echo "6️⃣  系统健康状态"
echo "------------------------------------------------------------"
HEALTH=$(curl -s http://localhost:8001/system/health 2>/dev/null || echo '{"overall":"unknown"}')
OVERALL=$(echo "$HEALTH" | jq -r '.overall')

if [ "$OVERALL" = "healthy" ]; then
    echo -e "${GREEN}✅ 系统健康${NC}"
else
    echo -e "${RED}❌ 系统状态: $OVERALL${NC}"
fi

# 显示关键组件
echo "   关键组件:"
echo "$HEALTH" | jq -r '.checks[] | "   \(.component): \(.status) - \(.message)"'
echo ""

# 总结
echo "============================================================"
echo "📊 检查总结"
echo "============================================================"

ISSUES=0

if [ "$MODE" != "live" ] && [ "$MODE" != "replay" ]; then
    echo -e "${RED}❌ 行情模式异常${NC}"
    ((ISSUES++))
fi

if [ "$HAS_BID" -eq 0 ] && [ "$STOCK_COUNT" -gt 0 ]; then
    echo -e "${RED}❌ bid/ask 数据全是 0${NC}"
    echo "   → 需要检查实时数据源字段名映射"
    ((ISSUES++))
fi

if [ "$OVERALL" != "healthy" ]; then
    echo -e "${RED}❌ 系统健康状态异常${NC}"
    ((ISSUES++))
fi

if [ "$ISSUES" -eq 0 ]; then
    echo -e "${GREEN}✅ 所有检查通过！${NC}"
else
    echo -e "${YELLOW}⚠️  发现 $ISSUES 个问题${NC}"
    echo ""
    echo "建议："
    echo "1. 查看详细文档: docs/realtime_data_flow_issue_20260914.md"
    echo "2. 运行诊断: python3 -m app.diagnostics.data_flow"
    echo "3. 查看日志: tail -100 /nas/qsg_monitor/logs/backend-dev.log"
fi

echo "============================================================"

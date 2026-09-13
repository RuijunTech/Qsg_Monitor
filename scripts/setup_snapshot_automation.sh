#!/bin/bash
# 静态快照自动化设置脚本
#
# 功能：
# 1. 安装 Cron 任务（每日自动生成快照）
# 2. 安装健康检查脚本
# 3. 测试快照生成

set -e

PROJECT_ROOT="/home/huajun/ai_projects/Qsg_Monitor"
LOG_DIR="/nas/qsg_monitor/logs"
SCRIPT_DIR="/home/huajun/scripts"

echo "=========================================="
echo "静态快照自动化设置"
echo "=========================================="
echo ""

# 1. 创建日志目录
echo "📁 创建日志目录..."
mkdir -p "$LOG_DIR"
chmod 755 "$LOG_DIR"
echo "✅ 日志目录: $LOG_DIR"
echo ""

# 2. 创建脚本目录
echo "📁 创建脚本目录..."
mkdir -p "$SCRIPT_DIR"
chmod 755 "$SCRIPT_DIR"
echo "✅ 脚本目录: $SCRIPT_DIR"
echo ""

# 3. 创建健康检查脚本
echo "📝 创建健康检查脚本..."
cat > "$SCRIPT_DIR/check_snapshot_health.sh" << 'HEALTH_SCRIPT'
#!/bin/bash
# 快照健康检查脚本

DATE=$(date +%Y%m%d)
SNAPSHOT="/nas/qsg_monitor/snapshots/${DATE}/pre_open.json"

echo "=========================================="
echo "快照健康检查 - ${DATE}"
echo "=========================================="
echo ""

# 检查文件存在
if [ ! -f "$SNAPSHOT" ]; then
    echo "❌ 快照文件不存在: $SNAPSHOT"
    echo "   请运行: python -m scripts.generate_daily_snapshot --date ${DATE}"
    exit 1
fi

# 检查文件大小
SIZE=$(stat -c%s "$SNAPSHOT")
SIZE_KB=$((SIZE / 1024))

if [ "$SIZE" -lt 1024 ]; then
    echo "❌ 快照文件过小: ${SIZE} bytes"
    exit 1
fi

# 检查 JSON 格式
if ! jq empty "$SNAPSHOT" 2>/dev/null; then
    echo "❌ JSON 格式错误"
    exit 1
fi

# 检查股票数量
COUNT=$(jq -r '.stock_count // 0' "$SNAPSHOT")

if [ "$COUNT" -lt 10 ]; then
    echo "❌ 股票数量过少: $COUNT"
    exit 1
fi

echo "✅ 快照健康检查通过"
echo ""
echo "详细信息:"
echo "  日期: $DATE"
echo "  文件大小: ${SIZE_KB} KB"
echo "  股票数量: $COUNT"
echo "  文件路径: $SNAPSHOT"
echo ""
HEALTH_SCRIPT

chmod +x "$SCRIPT_DIR/check_snapshot_health.sh"
echo "✅ 健康检查脚本: $SCRIPT_DIR/check_snapshot_health.sh"
echo ""

# 4. 测试健康检查脚本
echo "🧪 测试健康检查脚本..."
if "$SCRIPT_DIR/check_snapshot_health.sh"; then
    echo "✅ 健康检查通过"
else
    echo "⚠️  健康检查未通过（可能今天的快照还未生成）"
fi
echo ""

# 5. 设置 Cron 任务
echo "⏰ 设置 Cron 任务..."

# 检查是否已存在
if crontab -l 2>/dev/null | grep -q "generate_daily_snapshot"; then
    echo "⚠️  Cron 任务已存在，跳过"
else
    # 添加到 crontab
    (crontab -l 2>/dev/null; echo "# 每日 08:00 自动生成静态快照"; echo "0 8 * * * cd $PROJECT_ROOT && /usr/bin/python3 -m scripts.generate_daily_snapshot --date \$(date +\\%Y\\%m\\%d) >> $LOG_DIR/snapshot-gen.log 2>&1") | crontab -
    
    echo "✅ Cron 任务已添加"
    echo "   时间: 每日 08:00"
    echo "   日志: $LOG_DIR/snapshot-gen.log"
fi
echo ""

# 6. 显示当前 Cron 任务
echo "📋 当前 Cron 任务:"
echo "=========================================="
crontab -l | grep -A 1 "generate_daily_snapshot" || echo "（无）"
echo "=========================================="
echo ""

# 7. 测试快照生成
echo "🧪 测试快照生成（今天）..."
TODAY=$(date +%Y%m%d)

if python3 -m scripts.generate_daily_snapshot --date "$TODAY" --verify 2>/dev/null; then
    echo "✅ 今日快照已存在且有效"
else
    echo "⚠️  今日快照不存在或无效，尝试生成..."
    
    if cd "$PROJECT_ROOT" && python3 -m scripts.generate_daily_snapshot --date "$TODAY"; then
        echo "✅ 快照生成成功"
    else
        echo "❌ 快照生成失败（可能前一交易日数据缺失）"
        echo "   这不影响系统运行，明天会自动重试"
    fi
fi
echo ""

# 8. 总结
echo "=========================================="
echo "✅ 自动化设置完成"
echo "=========================================="
echo ""
echo "下一步:"
echo "  1. 每日 08:00 自动生成快照"
echo "  2. 日志路径: $LOG_DIR/snapshot-gen.log"
echo "  3. 手动检查: $SCRIPT_DIR/check_snapshot_health.sh"
echo "  4. 手动生成: cd $PROJECT_ROOT && python3 -m scripts.generate_daily_snapshot --date YYYYMMDD"
echo ""
echo "验证:"
echo "  curl \"http://localhost:8001/market/snapshot-static?date=$TODAY\" | jq '.'"
echo ""

#!/bin/bash
# 自动扫描数据目录并生成清单

DATA_DIR="/nas/qsg_monitor/csv/live-quote"
CONFIG_DIR="/nas/qsg_monitor/config"
MANIFEST="$CONFIG_DIR/data_manifest.txt"

echo "=========================================="
echo "扫描数据目录并生成清单"
echo "=========================================="
echo ""

# 创建配置目录
mkdir -p "$CONFIG_DIR"

# 生成清单
echo "# Qsg_Monitor 数据清单（自动生成于 $(date '+%Y-%m-%d %H:%M:%S'))" > "$MANIFEST"
echo "# 格式：日期 文件名 范围 类型 [备注]" >> "$MANIFEST"
echo "# 范围：limit(涨停板) | all(全市场)" >> "$MANIFEST"
echo "# 类型：tick | order | index" >> "$MANIFEST"
echo "" >> "$MANIFEST"

count=0

for date_dir in "$DATA_DIR"/202*; do
    if [ ! -d "$date_dir" ]; then
        continue
    fi
    
    date=$(basename "$date_dir")
    
    # 验证日期格式
    if ! [[ "$date" =~ ^[0-9]{8}$ ]]; then
        continue
    fi
    
    for file in "$date_dir"/*.csv; do
        if [ ! -f "$file" ]; then
            continue
        fi
        
        filename=$(basename "$file")
        
        # 根据文件名推断范围和类型
        if [[ "$filename" == *"limit"* ]]; then
            range="limit"
        else
            range="all"
        fi
        
        if [[ "$filename" == *"order"* ]]; then
            type="order"
        elif [[ "$filename" == *"index"* ]]; then
            type="index"
        else
            type="tick"
        fi
        
        # 检查文件大小
        size=$(stat -c%s "$file" 2>/dev/null || stat -f%z "$file" 2>/dev/null)
        size_mb=$((size / 1024 / 1024))
        
        if [ "$size_mb" -gt 0 ]; then
            note="${size_mb}MB"
        else
            note="小于1MB"
        fi
        
        echo "$date $filename $range $type # $note" >> "$MANIFEST"
        count=$((count + 1))
    done
done

echo "✅ 数据清单已生成: $MANIFEST"
echo "   共扫描 $count 个数据文件"
echo ""
echo "预览前 10 行:"
echo "=========================================="
head -20 "$MANIFEST" | grep -v "^#" | head -10
echo "=========================================="
echo ""
echo "完整清单:"
cat "$MANIFEST"

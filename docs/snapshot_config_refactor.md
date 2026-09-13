# 静态快照配置方案重构

## 问题诊断

### 1. 日期问题
❌ **20260913 不是交易日**
- 2026-09-13 是周日
- 不应该有行情数据
- 脚本应该验证交易日

### 2. 硬编码问题
❌ **当前方案硬编码路径**
```python
csv_path = Path(f"/nas/qsg_monitor/csv/live-quote/{prev_date}/tick.csv")
```

✅ **应该用配置文件**
```
/nas/qsg_monitor/config/data_manifest.txt
20260908 limit_tick.csv limit all
20260909 limit_tick.csv limit all
20260910 limit_tick.csv limit all
20260911 tick.csv all tick
```

---

## 推荐方案：数据清单文件

### 格式设计

```
# /nas/qsg_monitor/config/data_manifest.txt
# 
# 格式：交易日期 文件名 数据范围 数据类型 [备注]
# 数据范围：limit(涨停板) | all(全市场)
# 数据类型：tick | order | index
#
# 示例：
20260908 limit_tick.csv limit tick    # 仅涨停板 tick
20260909 limit_tick.csv limit tick
20260910 limit_tick.csv limit tick
20260911 tick.csv all tick            # 全市场 tick
```

### 优势
1. ✅ **灵活**：不用改代码
2. ✅ **清晰**：一眼看出哪天有什么数据
3. ✅ **可维护**：运维人员可以直接编辑
4. ✅ **可扩展**：支持多种数据类型

---

## 实施方案

### Phase 1: 创建数据清单

```bash
# 创建配置目录
mkdir -p /nas/qsg_monitor/config

# 创建数据清单
cat > /nas/qsg_monitor/config/data_manifest.txt << 'EOF'
# Qsg_Monitor 数据清单
# 格式：日期 文件名 范围 类型 [备注]
# 范围：limit(涨停板) | all(全市场)
# 类型：tick | order | index

# 2026年9月
20260908 limit_tick.csv limit tick
20260909 limit_tick.csv limit tick
20260910 limit_tick.csv limit tick
20260911 tick.csv all tick           # 全市场数据
EOF
```

### Phase 2: 修改快照生成脚本

```python
def load_data_manifest() -> dict[str, dict]:
    """加载数据清单
    
    Returns:
        {
            "20260911": {
                "filename": "tick.csv",
                "range": "all",
                "type": "tick",
                "note": "全市场数据"
            },
            ...
        }
    """
    manifest_path = Path("/nas/qsg_monitor/config/data_manifest.txt")
    
    if not manifest_path.exists():
        return {}
    
    manifest = {}
    
    with open(manifest_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            
            # 跳过注释和空行
            if not line or line.startswith('#'):
                continue
            
            parts = line.split()
            if len(parts) < 4:
                continue
            
            date = parts[0]
            filename = parts[1]
            data_range = parts[2]
            data_type = parts[3]
            note = ' '.join(parts[4:]) if len(parts) > 4 else ''
            
            manifest[date] = {
                "filename": filename,
                "range": data_range,
                "type": data_type,
                "note": note
            }
    
    return manifest


def load_prev_close_data(date: str) -> list[dict]:
    """从数据清单读取前一交易日的收盘数据"""
    
    # 1. 加载数据清单
    manifest = load_data_manifest()
    
    # 2. 获取前一交易日
    prev_date = get_prev_trading_date(date)
    
    # 3. 从清单中查找文件
    if prev_date not in manifest:
        print(f"❌ 数据清单中不存在日期: {prev_date}")
        print(f"   请编辑 /nas/qsg_monitor/config/data_manifest.txt 添加该日期")
        return []
    
    file_info = manifest[prev_date]
    csv_path = Path(f"/nas/qsg_monitor/csv/live-quote/{prev_date}/{file_info['filename']}")
    
    if not csv_path.exists():
        print(f"❌ 文件不存在: {csv_path}")
        return []
    
    print(f"✅ 使用数据清单: {prev_date} → {file_info['filename']} ({file_info['range']} {file_info['type']})")
    
    # 4. 读取数据...
    # (原有逻辑)
```

### Phase 3: 添加交易日验证

```python
def is_trading_day(date_str: str) -> bool:
    """简单判断是否为交易日
    
    规则：
    1. 不是周末
    2. （可选）不在节假日列表
    """
    dt = datetime.strptime(date_str, "%Y%m%d")
    
    # 周末
    if dt.weekday() >= 5:
        return False
    
    # TODO: 检查节假日列表
    
    return True


def generate_snapshot(date: str, force: bool = False) -> dict:
    """生成指定日期的静态快照"""
    
    # 1. 验证交易日
    if not is_trading_day(date):
        dt = datetime.strptime(date, "%Y%m%d")
        day_name = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][dt.weekday()]
        print(f"❌ {date} 不是交易日 ({day_name})")
        return {"error": "not_trading_day"}
    
    # 2. 其他逻辑...
```

---

## 运维工具

### 1. 数据清单管理脚本

```bash
#!/bin/bash
# scripts/manage_data_manifest.sh

MANIFEST="/nas/qsg_monitor/config/data_manifest.txt"

case "$1" in
    list)
        # 列出所有数据
        grep -v "^#" "$MANIFEST" | grep -v "^$"
        ;;
    
    add)
        # 添加数据条目
        DATE=$2
        FILE=$3
        RANGE=${4:-all}
        TYPE=${5:-tick}
        NOTE=$6
        
        echo "$DATE $FILE $RANGE $TYPE $NOTE" >> "$MANIFEST"
        echo "✅ 已添加: $DATE $FILE"
        ;;
    
    check)
        # 检查文件是否存在
        grep -v "^#" "$MANIFEST" | grep -v "^$" | while read date file range type note; do
            path="/nas/qsg_monitor/csv/live-quote/$date/$file"
            if [ -f "$path" ]; then
                echo "✅ $date $file"
            else
                echo "❌ $date $file (文件不存在)"
            fi
        done
        ;;
    
    *)
        echo "用法: $0 {list|add|check}"
        echo ""
        echo "  list              列出所有数据条目"
        echo "  add DATE FILE     添加数据条目"
        echo "  check             检查文件是否存在"
        ;;
esac
```

### 2. 自动扫描数据目录

```bash
#!/bin/bash
# scripts/scan_data_directory.sh
# 自动扫描数据目录并生成清单

DATA_DIR="/nas/qsg_monitor/csv/live-quote"
MANIFEST="/nas/qsg_monitor/config/data_manifest.txt"

echo "# Qsg_Monitor 数据清单（自动生成）" > "$MANIFEST"
echo "# 格式：日期 文件名 范围 类型" >> "$MANIFEST"
echo "" >> "$MANIFEST"

for date_dir in "$DATA_DIR"/202*; do
    if [ ! -d "$date_dir" ]; then
        continue
    fi
    
    date=$(basename "$date_dir")
    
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
        
        echo "$date $filename $range $type" >> "$MANIFEST"
    done
done

echo "✅ 数据清单已生成: $MANIFEST"
cat "$MANIFEST"
```

---

## 立即修复

### 1. 生成正确的数据清单

```bash
cd /home/huajun/ai_projects/Qsg_Monitor
bash scripts/scan_data_directory.sh
```

### 2. 验证清单

```bash
bash scripts/manage_data_manifest.sh check
```

### 3. 重新生成快照（使用交易日）

```bash
# 使用 20260911（周四，交易日）
python -m scripts.generate_daily_snapshot --date 20260911 --force
```

---

## 总结

### 问题
1. ❌ 20260913 是周日，不应该有数据
2. ❌ 硬编码文件路径，不灵活

### 方案
1. ✅ 使用数据清单文件配置
2. ✅ 添加交易日验证
3. ✅ 提供运维工具管理清单

### 下一步
1. 实施数据清单方案
2. 修复快照生成脚本
3. 重新生成正确的快照

---

**建议立即执行数据清单方案，避免硬编码问题。**

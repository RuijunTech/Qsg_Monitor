# 当前业务流程 vs 需求对比分析

**日期**: 2026-09-13  
**问题**: 前端显示"无回放数据"

---

## 当前实际流程

### 1. 启动回放
```bash
POST /quote/mode
{"mode": "replay", "date": "20260911", "speed": 5.0}
```

### 2. 回放运行时
- ✅ Tick 流开始播放
- ✅ 数据推送到内存（`quote_table`）
- ✅ 前端 SSE 接收 tick
- ✅ 前端显示实时行情

### 3. 回放停止后（当前状态）
- ❌ **内存清空**（`quote_table` 为空）
- ❌ **前端显示"无回放数据"**
- ❌ **无法查看历史快照**

---

## 你期望的流程

### Phase 1: 静态数据加载（盘前）

#### 1.1 可用日期列表
```
GET /quote/mode
→ available_dates: ["20260911", "20260910", ...]
```
**状态**: ✅ 已实现

#### 1.2 选定日期 → 加载静态快照
```
用户选择：20260911
↓
前端请求：GET /market/snapshot?date=20260911
↓
后端返回：09:15 的静态快照（5000+ 股票）
↓
前端展示：静态表格（昨收、涨停价等）
```
**状态**: ❌ **缺失**（当前只有实时内存数据）

#### 1.3 显示盘前状态
- 昨日收盘价
- 涨停价、跌停价
- 题材、概念
- **所有数据都是静态的**，来自文件

**状态**: ❌ **缺失**

---

### Phase 2: 回放启动（跑盘）

#### 2.1 用户点击"回放此日"
```
POST /quote/mode
{"mode": "replay", "date": "20260911", "speed": 1.0}
```
**状态**: ✅ 已实现

#### 2.2 回放流程（应该和实盘一致）
```
09:15:00 → 开始推送 tick
09:30:00 → 连续竞价开始
11:30:00 → 上午收盘
13:00:00 → 下午开盘
15:00:00 → 收盘
```

**当前实现**：
- ✅ Tick 推送正常
- ✅ 内存行情更新
- ✅ 前端实时刷新
- ❌ **回放停止后内存清空**

**期望实现**：
- ✅ 同上
- ✅ **回放暂停/停止时，内存保持当前状态**
- ✅ **可以随时快进、回退、暂停**

---

### Phase 3: 回放控制

#### 3.1 速度控制
```
POST /quote/mode {"speed": 10.0}  # 10倍速
POST /quote/mode {"speed": 0.5}   # 0.5倍速
```
**状态**: ✅ 已实现

#### 3.2 时间跳转
```
POST /quote/seek {"time": "14:00:00"}
→ 极速跳转到 14:00
→ 自动暂停
```
**状态**: ✅ 已实现

#### 3.3 暂停/恢复
```
POST /quote/pause   # 暂停
POST /quote/resume  # 恢复
```
**状态**: ✅ 已实现

---

## 核心差异对比

| 功能 | 你的需求 | 当前实现 | 差距 |
|------|----------|----------|------|
| **静态快照加载** | 选定日期后加载盘前数据 | ❌ 无 | **缺失** |
| **历史数据查看** | 回放停止后仍可查看 | ❌ 内存清空 | **缺失** |
| **盘前状态展示** | 昨收、涨停价等静态展示 | ❌ 无数据 | **缺失** |
| **回放数据持久** | 暂停后数据保留 | ❌ 停止后清空 | **缺失** |
| **Tick 回放** | 实时推送 | ✅ 正常 | ✅ 一致 |
| **速度控制** | 可调速 | ✅ 正常 | ✅ 一致 |
| **时间跳转** | 可快进 | ✅ 正常 | ✅ 一致 |

---

## 问题根因

### 1. 缺少静态快照 API

**现状**：
```python
GET /market/snapshot
→ 只返回内存中的实时数据
→ 回放停止 = 内存清空 = 无数据
```

**需求**：
```python
GET /market/snapshot?date=20260911
→ 从文件/数据库读取盘前快照
→ 独立于回放状态
```

### 2. 回放停止时清空内存

**现状**：
```python
# 回放停止时
quote_table.clear()  # 内存清空
```

**需求**：
```python
# 回放停止时
# 内存保持最后状态
# 或者自动保存快照
```

---

## 解决方案

### 方案 A：静态快照文件（推荐）

#### 数据准备
```bash
# 每日生成静态快照
/nas/qsg_monitor/snapshots/20260911/
  ├── pre_open.json       # 盘前快照（09:15）
  ├── open.json           # 开盘快照（09:30）
  ├── close.json          # 收盘快照（15:00）
  └── metadata.json       # 元数据
```

#### API 实现
```python
@router.get("/market/snapshot")
def get_snapshot(date: str | None = None):
    if date:
        # 返回指定日期的静态快照
        return load_snapshot_from_file(date)
    else:
        # 返回当前内存中的实时数据
        return get_realtime_snapshot()
```

#### 前端逻辑
```typescript
// 1. 用户选择日期
selectDate("20260911");

// 2. 加载盘前快照（静态）
const snapshot = await fetch("/api/market/snapshot?date=20260911");
// 显示静态表格

// 3. 用户点击"回放"
startReplay("20260911", speed=1.0);
// 开始接收实时 tick，动态更新表格

// 4. 用户暂停/停止
pauseReplay();
// 表格保持当前状态（不清空）
```

---

### 方案 B：回放不清空内存

#### 修改回放逻辑
```python
class QuoteControl:
    def stop(self):
        self.running = False
        # ❌ 不再清空内存
        # quote_table.clear()  # 删除这行
        
        # ✅ 保持最后状态
        # 或者保存快照到文件
```

#### 前端逻辑
```typescript
// 回放停止后
// 表格仍然显示最后一刻的数据
// 用户可以继续查看
```

---

## 推荐实施方案

### Phase 1: 静态快照生成（1小时）

```python
# scripts/generate_daily_snapshot.py

import json
from pathlib import Path

def generate_snapshot(date: str):
    """生成指定日期的静态快照"""
    
    # 1. 读取前一交易日收盘数据
    prev_close = load_prev_close(date)
    
    # 2. 计算涨停价、跌停价
    for stock in prev_close:
        stock['upper_limit'] = stock['prev_close'] * 1.10
        stock['lower_limit'] = stock['prev_close'] * 0.90
    
    # 3. 加载题材、概念
    concepts = load_concepts(date)
    
    # 4. 合并数据
    snapshot = merge_data(prev_close, concepts)
    
    # 5. 保存快照
    output_path = f"/nas/qsg_monitor/snapshots/{date}/pre_open.json"
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, 'w') as f:
        json.dump(snapshot, f, ensure_ascii=False)
    
    return snapshot
```

### Phase 2: 静态快照 API（30分钟）

```python
@router.get("/market/snapshot")
def get_snapshot(date: str | None = None):
    """获取市场快照
    
    Args:
        date: 交易日期 YYYYMMDD，不传则返回实时数据
    
    Returns:
        {"stocks": [...], "date": "20260911", "type": "static|realtime"}
    """
    if date:
        # 静态快照
        snapshot_path = f"/nas/qsg_monitor/snapshots/{date}/pre_open.json"
        if Path(snapshot_path).exists():
            with open(snapshot_path) as f:
                data = json.load(f)
            return {"stocks": data, "date": date, "type": "static"}
        else:
            raise HTTPException(404, f"日期 {date} 的快照不存在")
    else:
        # 实时数据
        stocks = list(quote_table.values())
        return {"stocks": stocks, "type": "realtime"}
```

### Phase 3: 前端适配（30分钟）

```typescript
// frontend/app/monitor/page.tsx

export default function MonitorPage() {
  const [selectedDate, setSelectedDate] = useState<string>("");
  const [isReplaying, setIsReplaying] = useState(false);

  // 1. 用户选择日期 → 加载静态快照
  const loadSnapshot = async (date: string) => {
    const res = await fetch(`/api/market/snapshot?date=${date}`);
    const data = await res.json();
    
    if (data.type === 'static') {
      // 显示静态表格
      setStocks(data.stocks);
      setIsReplaying(false);
    }
  };

  // 2. 用户点击"回放" → 启动回放
  const startReplay = async (date: string, speed: number) => {
    await fetch('/api/quote/mode', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({mode: 'replay', date, speed})
    });
    
    setIsReplaying(true);
    // 切换到实时 SSE 数据流
  };

  return (
    <div>
      <DateSelector onChange={loadSnapshot} />
      <ReplayControl onStart={startReplay} />
      <MarketTables stocks={stocks} />
    </div>
  );
}
```

---

## 实施优先级

### 立即（1-2小时）
1. ✅ 生成 20260911 静态快照
2. ✅ 实现静态快照 API
3. ✅ 前端适配显示静态数据

### 短期（1周）
1. 自动化每日快照生成
2. 回放停止时保留内存状态
3. 完善日期选择器

### 中期（M4/M5）
1. 快照数据入库（ClickHouse）
2. 支持任意时刻快照查询
3. 统一实盘/回放数据接口

---

## 总结

### 当前差距
1. ❌ **缺少静态快照**（盘前数据）
2. ❌ **回放停止后内存清空**
3. ❌ **无法查看历史数据**

### 核心需求
1. ✅ **静态快照加载**（选定日期立即可见）
2. ✅ **回放数据持久**（停止后不清空）
3. ✅ **盘前盘后一致**（和实盘流程统一）

### 推荐方案
**静态快照文件 + API**
- 每日生成快照（盘前、开盘、收盘）
- 前端先显示静态数据
- 回放时切换到实时流
- 停止后保持最后状态

---

**下一步**：实施静态快照方案，2小时完成。

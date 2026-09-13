# 数据流程确认与实施方案

**日期**: 2026-09-13 21:25  
**目标**: 确认当前流式数据流程，实施竞价强弱和连板数据

---

## 📊 当前数据流程（已确认）

### 1. CSV 逐行读取 ✅
**文件**: `service/app/quote/csv_replay.py`

```python
class CsvReplayQuoteSource(QuoteSource):
    async def stream(self) -> AsyncIterator[QuoteTick]:
        # ✅ 使用标准库 csv.DictReader 逐行读取（不是 pandas）
        with open(self._csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                tick = parse_tick_row(row)  # 解析单行
                if tick is None:
                    continue
                
                # 控制回放节奏
                await self._pace(tick, prev_ms, cur_ms)
                
                # ✅ 逐个 yield，不积累内存
                yield tick
```

**优点**：
- ✅ 逐行读取，内存稳定（不会一次加载 9GB）
- ✅ 异步流式处理
- ✅ 支持暂停/继续/快进

---

## 🔄 完整数据 Pipeline

### 架构图
```
CSV 文件 (tick.csv 9GB)
    ↓
csv.DictReader (逐行读取)
    ↓
parse_tick_row() (单行解析)
    ↓
QuoteTick 对象
    ↓
stream() 异步生成器 (yield 逐个)
    ↓
消费者（3个并行）:
    ├─→ 三条件报警引擎
    ├─→ Market 快照缓存
    └─→ 题材引擎
```

### 关键组件

#### 1. CSV 解析器
**文件**: `service/app/quote/source.py` (推测)

```python
def parse_tick_row(row: dict) -> QuoteTick | None:
    """
    从 CSV 行字典解析为 QuoteTick 对象
    
    输入: row = {
        'ts_code': '000001.SZ',
        'time': '09:30:01.500',
        'price': '10.50',
        'bid_p1': '10.49',
        'bid_v1': '100',
        # ... 更多字段
    }
    
    输出: QuoteTick(
        ts_code='000001.SZ',
        time='09:30:01.500',
        price=10.50,
        bid_p1=10.49,
        bid_v1=100,
        # ...
    )
    """
```

#### 2. 消费者驱动
**文件**: `service/app/quote/control.py`

```python
async def _consume_ticks(source: QuoteSource):
    """消费 tick 流，驱动三个下游引擎"""
    async for tick in source.stream():
        # 1. 三条件报警
        await alert_engine.process(tick)
        
        # 2. Market 快照更新
        market_snapshot.update(tick)
        
        # 3. 题材引擎
        await sector_engine.process(tick)
```

---

## 🎯 问题 2: 竞价强弱实施方案

### Step 1: 扩展 QuoteTick 数据结构

**文件**: `service/app/quote/models.py`

```python
@dataclass
class QuoteTick:
    ts_code: str
    time: str
    price: float
    
    # 一档
    bid_p1: float
    bid_v1: int
    ask_p1: float
    ask_v1: int
    
    # ✅ 新增：二档
    bid_p2: float = 0.0
    bid_v2: int = 0
    ask_p2: float = 0.0
    ask_v2: int = 0
    
    # ... 其他字段
```

### Step 2: 更新 CSV 解析

**文件**: `service/app/quote/source.py`

```python
def parse_tick_row(row: dict) -> QuoteTick | None:
    """解析 CSV 行"""
    
    # 现有解析
    ts_code = row.get('ts_code', '')
    time = row.get('time', '')
    price = safe_float(row.get('price', 0))
    bid_p1 = safe_float(row.get('bid_p1', 0))
    bid_v1 = safe_int(row.get('bid_v1', 0))
    ask_p1 = safe_float(row.get('ask_p1', 0))
    ask_v1 = safe_int(row.get('ask_v1', 0))
    
    # ✅ 新增：二档解析
    bid_p2 = safe_float(row.get('bid_p2', 0))
    bid_v2 = safe_int(row.get('bid_v2', 0))
    ask_p2 = safe_float(row.get('ask_p2', 0))
    ask_v2 = safe_int(row.get('ask_v2', 0))
    
    return QuoteTick(
        ts_code=ts_code,
        time=time,
        price=price,
        bid_p1=bid_p1,
        bid_v1=bid_v1,
        ask_p1=ask_p1,
        ask_v1=ask_v1,
        # ✅ 新增字段
        bid_p2=bid_p2,
        bid_v2=bid_v2,
        ask_p2=ask_p2,
        ask_v2=ask_v2,
        # ...
    )
```

### Step 3: 扩展 Market 快照

**文件**: `service/app/market/snapshot.py`

```python
@dataclass
class QuoteSnapshot:
    # ... 现有字段 ...
    
    # ✅ 新增：二档
    bid_p2: float = 0.0
    bid_v2: int = 0
    ask_p2: float = 0.0
    ask_v2: int = 0
    
    # ✅ 竞价强弱（计算属性）
    @property
    def auction_bid_spread(self) -> int:
        """竞价买方强度：(买一量 + 买二量) - (卖一量 + 卖二量)"""
        return (self.bid_v1 + self.bid_v2) - (self.ask_v1 + self.ask_v2)
    
    @property
    def auction_bid_amount_spread(self) -> float:
        """竞价买方金额差（万元）"""
        bid_amt = (self.bid_p1 * self.bid_v1 + self.bid_p2 * self.bid_v2) / 10000
        ask_amt = (self.ask_p1 * self.ask_v1 + self.ask_p2 * self.ask_v2) / 10000
        return bid_amt - ask_amt

# ✅ 更新快照时从 QuoteTick 复制
def update_snapshot_from_tick(snapshot: QuoteSnapshot, tick: QuoteTick):
    snapshot.bid_p1 = tick.bid_p1
    snapshot.bid_v1 = tick.bid_v1
    snapshot.ask_p1 = tick.ask_p1
    snapshot.ask_v1 = tick.ask_v1
    
    # ✅ 新增：二档
    snapshot.bid_p2 = tick.bid_p2
    snapshot.bid_v2 = tick.bid_v2
    snapshot.ask_p2 = tick.ask_p2
    snapshot.ask_v2 = tick.ask_v2
```

### Step 4: API 返回

**文件**: `service/app/market/router.py`

```python
@router.get("/stocks")
def get_market_stocks() -> list[dict]:
    """返回市场快照"""
    stocks = []
    for snapshot in market_cache.get_all():
        stocks.append({
            # ... 现有字段 ...
            
            # ✅ 新增：二档
            'bid_p2': snapshot.bid_p2,
            'bid_v2': snapshot.bid_v2,
            'ask_p2': snapshot.ask_p2,
            'ask_v2': snapshot.ask_v2,
            
            # ✅ 竞价强弱
            'auction_bid_spread': snapshot.auction_bid_spread,
            'auction_bid_amount_spread': snapshot.auction_bid_amount_spread,
        })
    return stocks
```

### Step 5: 前端显示

**文件**: `frontend/components/MarketTables.tsx`

```typescript
// 数据类型扩展
interface StockRow {
  // ... 现有字段 ...
  
  // 二档
  bid_p2: number;
  bid_v2: number;
  ask_p2: number;
  ask_v2: number;
  
  // 竞价强弱
  auction_bid_spread: number;
  auction_bid_amount_spread: number;
}

// 添加列
const COLUMNS = [
  // ... 现有列 ...
  
  ch.accessor('auction_bid_spread', {
    header: '竞价强弱',
    cell: (i) => {
      const row = i.row.original;
      if (!row.auction_status) return <span className="text-gray-400">-</span>;
      
      const volSpread = row.auction_bid_spread || 0;
      const amtSpread = row.auction_bid_amount_spread || 0;
      
      return (
        <div style={{ fontSize: 11, textAlign: 'right' }}>
          <div style={{ color: volSpread > 0 ? '#c0392b' : '#27ae60' }}>
            量: {(volSpread / 100).toFixed(0)}手
          </div>
          <div style={{ color: amtSpread > 0 ? '#c0392b' : '#27ae60' }}>
            额: {amtSpread.toFixed(0)}万
          </div>
        </div>
      );
    },
    enableSorting: true,
  }),
];
```

---

## 🎯 问题 3: 连板数据实施方案

### 数据流程
```
Tushare API
    ↓
scripts/load_prev_limit_data.py (定时执行)
    ↓
/nas/qsg_monitor/cache/prev_limit/20260910.json (缓存)
    ↓
app/market/prev_limit.py (内存加载)
    ↓
回放启动时自动加载
    ↓
market/snapshot.py (填充 prev_times 字段)
```

### Step 1: Tushare 数据加载脚本

**文件**: `service/scripts/load_prev_limit_data.py`

```python
"""
加载前一交易日的涨停数据

用法：
    python -m scripts.load_prev_limit_data 20260910
    
输出：
    /nas/qsg_monitor/cache/prev_limit/20260910.json
"""

import json
import sys
from pathlib import Path
import tushare as ts

def load_prev_limit_list(trade_date: str) -> dict[str, dict]:
    """从 Tushare 获取涨停列表"""
    pro = ts.pro_api()
    
    df = pro.limit_list_d(
        trade_date=trade_date,
        fields='ts_code,name,close,pct_chg,limit_times,first_time,last_time,fc_ratio,fd_amount'
    )
    
    result = {}
    for _, row in df.iterrows():
        ts_code = row['ts_code']
        result[ts_code] = {
            'limit_times': int(row['limit_times']) if row['limit_times'] else 0,
            'first_time': str(row['first_time']) if row['first_time'] else '',
            'last_time': str(row['last_time']) if row['last_time'] else '',
            'fc_ratio': float(row['fc_ratio']) if row['fc_ratio'] else 0.0,
            'fd_amount': float(row['fd_amount']) if row['fd_amount'] else 0.0,
        }
    
    return result

def save_prev_limit_cache(date: str) -> int:
    """保存到本地缓存"""
    data = load_prev_limit_list(date)
    
    cache_dir = Path('/nas/qsg_monitor/cache/prev_limit')
    cache_dir.mkdir(parents=True, exist_ok=True)
    
    cache_file = cache_dir / f'{date}.json'
    
    with open(cache_file, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    
    print(f'✅ 保存昨日涨停数据: {len(data)} 只，路径: {cache_file}')
    return len(data)

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('用法: python -m scripts.load_prev_limit_data 20260910')
        sys.exit(1)
    
    date = sys.argv[1]
    count = save_prev_limit_cache(date)
    print(f'✅ 完成，共 {count} 只涨停股票')
```

### Step 2: 盘前加载模块

**文件**: `service/app/market/prev_limit.py`

```python
"""前一交易日涨停数据管理"""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# 全局缓存
prev_limit_dict: dict[str, dict] = {}

def load_prev_limit_from_cache(date: str) -> dict[str, dict]:
    """从缓存加载昨日涨停数据
    
    Args:
        date: 交易日期 YYYYMMDD
        
    Returns:
        {
            "000001.SZ": {
                "limit_times": 3,
                "first_time": "09:30:05",
                "last_time": "14:55:32",
                "fc_ratio": 128.5,
                "fd_amount": 25600.0
            },
            ...
        }
    """
    global prev_limit_dict
    
    cache_file = Path(f'/nas/qsg_monitor/cache/prev_limit/{date}.json')
    
    if not cache_file.exists():
        logger.warning(f'⚠️  昨日涨停缓存不存在: {cache_file}')
        prev_limit_dict = {}
        return {}
    
    try:
        with open(cache_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        prev_limit_dict = data
        logger.info(f'✅ 加载昨日涨停数据: {len(data)} 只')
        return data
    
    except Exception as e:
        logger.error(f'❌ 加载昨日涨停数据失败: {e}')
        prev_limit_dict = {}
        return {}

def get_prev_limit_times(ts_code: str) -> int:
    """获取股票昨日连板次数"""
    return prev_limit_dict.get(ts_code, {}).get('limit_times', 0)

def is_prev_limit(ts_code: str) -> bool:
    """是否昨日涨停"""
    return ts_code in prev_limit_dict

def get_prev_limit_info(ts_code: str) -> dict | None:
    """获取昨日涨停详细信息"""
    return prev_limit_dict.get(ts_code)
```

### Step 3: 回放启动时加载

**文件**: `service/app/quote/control.py`

```python
from ..market.prev_limit import load_prev_limit_from_cache

def get_prev_trading_date(date: str) -> str:
    """获取前一交易日（简化版，实际需要交易日历）"""
    # TODO: 使用真实交易日历
    from datetime import datetime, timedelta
    d = datetime.strptime(date, '%Y%m%d')
    prev = d - timedelta(days=1)
    # 跳过周末（简化）
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    return prev.strftime('%Y%m%d')

class QuoteControl:
    async def _start_replay(self, date: str, speed: float, csv_path: str):
        """启动回放"""
        
        # ✅ 1. 加载昨日涨停数据
        prev_date = get_prev_trading_date(date)
        logger.info(f'加载昨日涨停数据: {prev_date}')
        load_prev_limit_from_cache(prev_date)
        
        # 2. 创建回放源
        source = CsvReplayQuoteSource(csv_path, speed=speed)
        
        # 3. 启动消费任务
        await self._consume_ticks(source)
```

### Step 4: 填充快照字段

**文件**: `service/app/market/snapshot.py`

```python
from .prev_limit import get_prev_limit_times

def update_snapshot_from_tick(snapshot: QuoteSnapshot, tick: QuoteTick):
    """更新快照"""
    # ... 现有更新 ...
    
    # ✅ 填充昨日连板次数
    if snapshot.prev_times == 0:  # 只在首次更新时填充
        snapshot.prev_times = get_prev_limit_times(tick.ts_code)
```

---

## 📝 实施步骤总结

### 竞价强弱（1小时）
1. ✅ 数据确认（已完成）
2. ⏳ 扩展 QuoteTick 数据结构（10分钟）
3. ⏳ 更新 CSV 解析（10分钟）
4. ⏳ 扩展 QuoteSnapshot（10分钟）
5. ⏳ 更新 API 返回（10分钟）
6. ⏳ 前端显示（20分钟）

### 连板数据（1.5小时）
1. ✅ 数据确认（已完成）
2. ⏳ Tushare 加载脚本（30分钟）
3. ⏳ 盘前加载模块（20分钟）
4. ⏳ 回放启动集成（20分钟）
5. ⏳ 测试验证（20分钟）

---

## ✅ 数据流程确认

### 内存使用 ✅
- ✅ CSV 逐行读取（不积累）
- ✅ 异步流式处理
- ✅ 不会一次加载 9GB

### Pipeline 架构 ✅
- ✅ CSV → 逐行解析 → QuoteTick
- ✅ QuoteTick → 3个消费者并行
- ✅ 快照缓存 → API 返回

---

**流程确认完成！可以开始实施。是否立即开始？**

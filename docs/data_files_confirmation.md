# 数据文件确认报告

**日期**: 2026-09-13 21:18  
**状态**: ✅ 确认完成

---

## ✅ 数据文件确认

### 1. 全市场 CSV 文件
**路径**: `/nas/qsg_monitor/csv/live-quote/20260911/tick.csv`

**文件信息**:
- ✅ 文件存在
- ✅ 文件大小: 9.0 GB
- ✅ 全市场数据（约5000只股票）

### 2. 盘口数据（完整十档）
**检查结果**: ✅ 完整

**买盘（Bid）**:
```
bid_p1, bid_p2, bid_p3, ..., bid_p10  # 买1-10价
bid_v1, bid_v2, bid_v3, ..., bid_v10  # 买1-10量
```

**卖盘（Ask）**:
```
ask_p1, ask_p2, ask_p3, ..., ask_p10  # 卖1-10价
ask_v1, ask_v2, ask_v3, ..., ask_v10  # 卖1-10量
```

---

## ✅ 回放配置确认

### 文件优先级（已正确配置）
**代码**: `service/app/quote/control.py`

```python
REPLAY_FILE_CANDIDATES = ("tick.csv", "limit_tick.csv", "tick_100k.csv")
```

**优先级**:
1. ✅ `tick.csv` - 全市场数据（9.0GB）**← 优先使用**
2. `limit_tick.csv` - 涨停股票（123MB）
3. `tick_100k.csv` - 测试数据

**结论**: 
- ✅ 回放会优先使用全市场文件
- ✅ 配置正确，无需修改

---

## 📊 可用数据汇总

### 20260911 数据文件

| 文件 | 大小 | 范围 | 用途 |
|------|------|------|------|
| `tick.csv` | 9.0GB | 全市场 | ✅ 回放优先使用 |
| `limit_tick.csv` | 123MB | 涨停股票 | 备用 |
| `limit_order.csv` | 132B | 涨停订单 | 测试数据 |

### 数据字段（tick.csv）

**价格字段**: ✅
- open, high, low, close, price

**盘口数据**: ✅
- 买1-10价：bid_p1 ~ bid_p10
- 买1-10量：bid_v1 ~ bid_v10
- 卖1-10价：ask_p1 ~ ask_p10
- 卖1-10量：ask_v1 ~ ask_v10

---

## 🎯 竞价强弱功能实施

### 数据就绪 ✅
- ✅ CSV 有完整十档数据
- ✅ bid_p2, bid_v2 存在
- ✅ ask_p2, ask_v2 存在

### 实施方案

#### Step 1: 扩展后端数据结构（30分钟）

**文件**: `service/app/market/snapshot.py`

```python
@dataclass
class QuoteSnapshot:
    # ... 现有字段 ...
    
    # 新增：二档行情
    bid_p2: float = 0.0
    bid_v2: int = 0
    ask_p2: float = 0.0
    ask_v2: int = 0
    
    # 竞价强弱（自动计算）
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
```

#### Step 2: 更新 CSV 解析（15分钟）

**文件**: `service/app/quote/csv_replay.py`

```python
def parse_tick_row(row: dict) -> QuoteTick | None:
    # ... 现有解析 ...
    
    # 添加二档数据
    bid_p2 = safe_float(row.get('bid_p2', 0))
    bid_v2 = safe_int(row.get('bid_v2', 0))
    ask_p2 = safe_float(row.get('ask_p2', 0))
    ask_v2 = safe_int(row.get('ask_v2', 0))
    
    return QuoteTick(
        # ... 现有字段 ...
        bid_p2=bid_p2,
        bid_v2=bid_v2,
        ask_p2=ask_p2,
        ask_v2=ask_v2,
    )
```

#### Step 3: 前端显示（15分钟）

**文件**: `frontend/components/MarketTables.tsx`

```typescript
// 添加列定义
{
  id: 'auction_strength',
  header: '竞价强弱',
  accessorFn: (row) => {
    if (!row.auction_status) return null;
    
    const volSpread = row.auction_bid_spread || 0;
    const amtSpread = row.auction_bid_amount_spread || 0;
    
    return (
      <div style={{ fontSize: 11 }}>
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
}
```

**预计工作量**: 1小时

---

## 📋 连板数据实施方案

### 需求
- 开盘前显示昨日连板股票
- 来源：Tushare `limit_list_d` 表
- 字段：连板次数、首次涨停时间、封单金额

### 实施步骤

#### Step 1: Tushare 数据加载脚本（30分钟）

**文件**: `service/scripts/load_prev_limit_data.py`

```python
import json
from pathlib import Path
import tushare as ts

def load_prev_limit_list(trade_date: str) -> dict:
    """从 Tushare 加载涨停数据"""
    pro = ts.pro_api()
    df = pro.limit_list_d(
        trade_date=trade_date,
        fields='ts_code,name,close,pct_chg,limit_times,first_time,last_time,fc_ratio,fd_amount'
    )
    
    result = {}
    for _, row in df.iterrows():
        ts_code = row['ts_code']
        result[ts_code] = {
            'limit_times': int(row['limit_times']),
            'first_time': row['first_time'],
            'last_time': row['last_time'],
            'fc_ratio': float(row['fc_ratio']),
            'fd_amount': float(row['fd_amount']),
        }
    
    return result

def save_prev_limit_cache(date: str):
    """保存到缓存"""
    data = load_prev_limit_list(date)
    cache_dir = Path('/nas/qsg_monitor/cache/prev_limit')
    cache_dir.mkdir(parents=True, exist_ok=True)
    
    cache_file = cache_dir / f'{date}.json'
    with open(cache_file, 'w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    
    print(f'✅ 保存: {len(data)} 只，{cache_file}')
```

#### Step 2: 盘前加载模块（30分钟）

**文件**: `service/app/market/prev_limit.py`

```python
import json
from pathlib import Path

prev_limit_dict: dict[str, dict] = {}

def load_prev_limit_from_cache(date: str) -> dict:
    """从缓存加载昨日涨停数据"""
    global prev_limit_dict
    
    cache_file = Path(f'/nas/qsg_monitor/cache/prev_limit/{date}.json')
    if not cache_file.exists():
        print(f'⚠️  缓存不存在: {cache_file}')
        return {}
    
    with open(cache_file, 'r') as f:
        data = json.load(f)
    
    prev_limit_dict = data
    print(f'✅ 加载昨日涨停: {len(data)} 只')
    return data

def get_prev_limit_times(ts_code: str) -> int:
    """获取昨日连板次数"""
    return prev_limit_dict.get(ts_code, {}).get('limit_times', 0)
```

#### Step 3: 回放启动时加载（15分钟）

**文件**: `service/app/quote/control.py`

```python
from ..market.prev_limit import load_prev_limit_from_cache

class QuoteControl:
    async def _start_replay(self, date: str, speed: float, ...):
        # 1. 加载昨日涨停数据
        prev_date = get_prev_trading_date(date)
        load_prev_limit_from_cache(prev_date)
        
        # 2. 启动回放
        # ...
```

**预计工作量**: 1.5小时

---

## 🎯 实施优先级

### 立即实施（1小时）
1. **竞价强弱功能**
   - 数据已确认
   - CSV 有完整十档
   - 前后端改动小

### 短期实施（1.5小时）
2. **连板数据加载**
   - 需要 Tushare 权限
   - 盘前数据流程
   - 缓存机制

---

## ✅ 验证清单

- [x] 全市场 CSV 文件存在
- [x] 文件大小正常（9.0GB）
- [x] 十档盘口数据完整
- [x] 回放配置正确（优先使用全市场文件）
- [ ] 竞价强弱功能（待实施）
- [ ] 连板数据加载（待实施）

---

## 📝 总结

### 数据准备
- ✅ 全市场数据就绪（tick.csv 9.0GB）
- ✅ 十档盘口数据完整
- ✅ 回放配置正确

### 功能实施
- ⏳ 竞价强弱（1小时，立即可做）
- ⏳ 连板数据（1.5小时，需 Tushare）

### 风险提示
**9GB 文件可能导致内存问题**：
- 当前：使用流式读取（pandas chunksize）
- 建议：监控内存使用
- 备选：继续使用 limit_tick.csv（123MB）

---

**数据确认完成！可以开始实施竞价强弱和连板数据功能。**

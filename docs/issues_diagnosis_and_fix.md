# 问题诊断与修复方案

**日期**: 2026-09-13  
**问题**: K线无数据、竞价数据缺失、连板数据缺失

---

## 问题 1: K线数据看不到

### 诊断

**后端测试**：
```bash
curl "http://localhost:8001/market/bars?code=000070&trade_date=20260911&start_time=09:30:00&end_time=15:00:00"
→ ✅ 返回 331 根 bar
```

**前端代码**：
```typescript
// StockChart.tsx
fetch(`/api/market/bars?code=${code}&trade_date=${tradeDate}`)
```

**问题根因**：
前端 `/api` 路径依赖 Next.js 的 API 路由或 rewrites 配置，但 `next.config.mjs` 中**没有配置代理**。

### 解决方案 A：添加 rewrites（推荐）

**修改**: `frontend/next.config.mjs`

```javascript
/** @type {import('next').NextConfig} */
const nextConfig = {
  eslint: { ignoreDuringBuilds: true },
  
  // 添加 API 代理
  async rewrites() {
    const apiBase = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8001';
    return [
      {
        source: '/api/:path*',
        destination: `${apiBase}/:path*`,
      },
    ];
  },
};

export default nextConfig;
```

### 解决方案 B：使用完整 URL

**修改**: `frontend/components/StockChart.tsx`

```typescript
const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8001';

const fetchBars = async () => {
  const res = await fetch(
    `${API_BASE}/market/bars?code=${code}&trade_date=${tradeDate}&start_time=09:30:00&end_time=15:00:00`
  );
  // ...
};
```

---

## 问题 2: 竞价阶段买卖强弱数据缺失

### 需求
```
竞价阶段需要：
- 买一价、买一量
- 卖一价、卖一量
- 买二价、买二量  ← 当前缺失
- 卖二价、卖二量  ← 当前缺失

用于计算：
- 买卖价差
- 买卖量差
- 竞价强弱
```

### 当前状态

**后端数据结构** (`app/market/snapshot.py`):
```python
class QuoteSnapshot:
    bid_p1: float  # 买一价  ✅
    bid_v1: int    # 买一量  ✅
    ask_p1: float  # 卖一价  ✅
    ask_v1: int    # 卖一量  ✅
    # 买二、卖二 ❌ 缺失
```

**前端显示** (`components/MarketTables.tsx`):
```typescript
// #49 集合竞价挂单强弱
pending_vol_spread: number | null;  // 挂单量差
pending_amt_spread: number | null;  // 挂单金额差
```

### 解决方案

#### Step 1: 扩展后端数据结构

**文件**: `service/app/market/snapshot.py`

```python
@dataclass
class QuoteSnapshot:
    # ... 现有字段 ...
    
    # 五档行情（扩展）
    bid_p1: float = 0.0
    bid_v1: int = 0
    ask_p1: float = 0.0
    ask_v1: int = 0
    
    # 新增：二档行情
    bid_p2: float = 0.0
    bid_v2: int = 0
    ask_p2: float = 0.0
    ask_v2: int = 0
    
    # 竞价强弱（自动计算）
    @property
    def auction_bid_spread(self) -> float:
        """竞价买方强度：(买一量 + 买二量) - (卖一量 + 卖二量)"""
        return (self.bid_v1 + self.bid_v2) - (self.ask_v1 + self.ask_v2)
    
    @property
    def auction_bid_amount_spread(self) -> float:
        """竞价买方金额差（万元）"""
        bid_amt = (self.bid_p1 * self.bid_v1 + self.bid_p2 * self.bid_v2) / 10000
        ask_amt = (self.ask_p1 * self.ask_v1 + self.ask_p2 * self.ask_v2) / 10000
        return bid_amt - ask_amt
```

#### Step 2: 更新 CSV 解析

**文件**: `service/app/quote/csv_replay.py`

```python
def parse_tick_row(row: dict) -> QuoteTick | None:
    # ... 现有解析 ...
    
    # 添加二档数据解析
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

#### Step 3: 前端显示

**文件**: `frontend/components/MarketTables.tsx`

```typescript
// 添加列定义
{
  id: 'auction_strength',
  header: '竞价强弱',
  accessorFn: (row) => {
    if (!row.auction_status) return null;
    
    const volSpread = row.pending_vol_spread || 0;
    const amtSpread = row.pending_amt_spread || 0;
    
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

---

## 问题 3: 连板数据缺失

### 需求
```
开盘前需要导入昨日连板数据：
- 来源：Tushare limit_list_d 表
- 字段：连板次数、首次涨停时间、封单金额等
- 用途：标识连板股票、计算今日连板N
```

### 当前状态

**后端字段** (`app/market/router.py`):
```python
# 连板相关
prev_times: int = 0        # 昨日连板数  ← 数据来源？
today_n: int = 0           # 今日连板N
```

**数据来源未明确**：
- ❌ 没有看到从 Tushare 加载 `limit_list_d` 的代码
- ❌ 没有盘前数据初始化流程

### 解决方案

#### Step 1: 创建盘前数据加载脚本

**文件**: `service/scripts/load_prev_limit_data.py`

```python
"""
加载前一交易日的涨停数据

功能：
1. 从 Tushare 获取 limit_list_d 数据
2. 写入本地缓存
3. 供盘前初始化使用
"""

import json
from pathlib import Path
from datetime import datetime
import tushare as ts

def load_prev_limit_list(trade_date: str) -> dict[str, dict]:
    """
    加载指定日期的涨停列表
    
    Returns:
        {
            "000070.SZ": {
                "limit_times": 3,      # 连板次数
                "first_time": "09:30:05",
                "last_time": "14:55:32",
                "fc_ratio": 128.5,     # 封成比
                "fd_amount": 25600.0,  # 封单金额（万元）
            },
            ...
        }
    """
    pro = ts.pro_api()
    
    # 获取涨停数据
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
    """保存到本地缓存"""
    data = load_prev_limit_list(date)
    
    cache_dir = Path('/nas/qsg_monitor/cache/prev_limit')
    cache_dir.mkdir(parents=True, exist_ok=True)
    
    cache_file = cache_dir / f'{date}.json'
    
    with open(cache_file, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    
    print(f'✅ 保存昨日涨停数据: {len(data)} 只，路径: {cache_file}')
    return data


if __name__ == '__main__':
    import sys
    
    if len(sys.argv) < 2:
        print('用法: python -m scripts.load_prev_limit_data 20260910')
        sys.exit(1)
    
    date = sys.argv[1]
    save_prev_limit_cache(date)
```

#### Step 2: 盘前初始化流程

**文件**: `service/app/market/prev_limit.py`

```python
"""前一交易日涨停数据管理"""

import json
from pathlib import Path

# 全局缓存
prev_limit_dict: dict[str, dict] = {}


def load_prev_limit_from_cache(date: str) -> dict[str, dict]:
    """从缓存加载昨日涨停数据"""
    global prev_limit_dict
    
    cache_file = Path(f'/nas/qsg_monitor/cache/prev_limit/{date}.json')
    
    if not cache_file.exists():
        print(f'⚠️  昨日涨停缓存不存在: {cache_file}')
        return {}
    
    try:
        with open(cache_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        prev_limit_dict = data
        print(f'✅ 加载昨日涨停数据: {len(data)} 只')
        return data
    
    except Exception as e:
        print(f'❌ 加载昨日涨停数据失败: {e}')
        return {}


def get_prev_limit_times(ts_code: str) -> int:
    """获取股票昨日连板次数"""
    return prev_limit_dict.get(ts_code, {}).get('limit_times', 0)


def is_prev_limit(ts_code: str) -> bool:
    """是否昨日涨停"""
    return ts_code in prev_limit_dict
```

#### Step 3: 回放启动时加载

**文件**: `service/app/quote/control.py`

```python
from ..market.prev_limit import load_prev_limit_from_cache, get_prev_limit_times

class QuoteControl:
    def start_replay(self, date: str, speed: float):
        """启动回放"""
        # 1. 加载昨日涨停数据
        prev_date = get_prev_trading_date(date)
        load_prev_limit_from_cache(prev_date)
        
        # 2. 启动回放
        # ...
```

#### Step 4: 数据校验端点

**文件**: `service/app/market/router.py`

```python
@router.get("/data-health")
def get_data_health() -> dict:
    """数据健康检查
    
    Returns:
        {
            "prev_limit_loaded": true,
            "prev_limit_count": 62,
            "snapshot_count": 5219,
            "checks": [...]
        }
    """
    from .prev_limit import prev_limit_dict
    
    checks = []
    
    # 检查昨日涨停数据
    prev_limit_ok = len(prev_limit_dict) > 0
    checks.append({
        'check': 'prev_limit_data',
        'passed': prev_limit_ok,
        'message': f'昨日涨停数据: {len(prev_limit_dict)} 只' if prev_limit_ok else '昨日涨停数据未加载'
    })
    
    # 检查快照数据
    snapshot_ok = len(quote_table) > 0
    checks.append({
        'check': 'snapshot_data',
        'passed': snapshot_ok,
        'message': f'快照数据: {len(quote_table)} 只' if snapshot_ok else '快照数据为空'
    })
    
    all_passed = all(c['passed'] for c in checks)
    
    return {
        'all_passed': all_passed,
        'prev_limit_loaded': prev_limit_ok,
        'prev_limit_count': len(prev_limit_dict),
        'snapshot_count': len(quote_table),
        'checks': checks
    }
```

---

## 实施优先级

### 立即（必需）
1. **修复 K 线代理**（5分钟）
   - 添加 rewrites 配置
   - 或使用完整 URL

2. **数据健康检查端点**（10分钟）
   - `/market/data-health`
   - 前端显示数据状态

### 短期（1-2天）
3. **竞价二档数据**（2-3小时）
   - 扩展后端数据结构
   - 更新 CSV 解析
   - 前端显示竞价强弱

4. **昨日涨停数据**（2-3小时）
   - Tushare 数据加载脚本
   - 盘前初始化流程
   - 缓存管理

### 中期（1周）
5. **完整盘前流程**
   - 自动化数据准备
   - 数据校验
   - 错误处理

---

## 验证清单

### K线修复
- [ ] 添加 API 代理配置
- [ ] 重新构建前端
- [ ] 测试 K 线显示

### 数据健康检查
- [ ] 实现 `/market/data-health` 端点
- [ ] 前端显示数据状态
- [ ] 测试各种数据缺失场景

### 竞价数据
- [ ] CSV 是否包含二档数据
- [ ] 后端解析二档数据
- [ ] 前端显示竞价强弱

### 连板数据
- [ ] Tushare 数据加载脚本
- [ ] 盘前初始化流程
- [ ] 连板标签显示

---

**建议立即修复 K 线问题，然后逐步实施其他功能。**

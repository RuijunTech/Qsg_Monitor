# 实时 K 线实现方案

## 问题诊断

### 当前实现
1. **后端**: 只查询 DuckDB 中已完成的 bar（分钟结束才写入）
2. **前端**: 只在打开侧边栏时获取一次 K 线数据，无定时刷新
3. **架构**: 缺少"当前未完成分钟"的实时 bar 计算

### 用户期望
- 实盘/回放时，**实时看到当前分钟正在形成的 K 线**
- K 线随 tick 更新而动态变化（OHLC 随时可能改变）
- X 轴统一显示 09:30-11:30, 13:00-15:00（有数据的部分才显示 bar）

---

## 解决方案

### 方案 A：后端实时聚合（推荐）

#### 后端实现
1. **新增 `/market/bars/realtime` 端点**
   - 查询 DuckDB 中已完成的 bar
   - **+ 计算当前分钟的未完成 bar**（从内存中的 tick 聚合）
   - 返回完整序列（已完成 + 未完成）

2. **实现 `InMemoryBarAggregator`**
   - 监听 QuoteTick 流
   - 滚动维护当前分钟窗口
   - 提供 `get_current_bar(code)` API

3. **修改 `StreamingBarAggregator`**
   - 保留当前分钟窗口到全局状态
   - 供 API 查询

#### 前端实现
1. **StockChart 添加定时刷新**
   ```typescript
   useEffect(() => {
     const interval = setInterval(() => {
       fetch(`/api/market/bars/realtime?code=${code}&trade_date=${tradeDate}`)
         .then(res => res.json())
         .then(data => setBars(data.bars))
     }, 2000); // 每2秒刷新
     
     return () => clearInterval(interval);
   }, [code, tradeDate]);
   ```

2. **X 轴时间范围固定**
   ```typescript
   chart.applyOptions({
     timeScale: {
       rightOffset: 10,
       barSpacing: 6,
       minBarSpacing: 2,
       // 固定可见范围为全天
       visibleRange: {
         from: `${tradeDate} 09:30:00`,
         to: `${tradeDate} 15:00:00`,
       }
     }
   });
   ```

---

### 方案 B：前端轮询 + 后端缓存

#### 后端实现
1. **修改 `/market/bars` 端点**
   - 添加 `include_current=true` 参数
   - 查询 DuckDB + 计算当前未完成 bar

2. **全局状态维护**
   ```python
   # app/market/state.py
   class CurrentBarCache:
       def __init__(self):
           self.bars = {}  # {code: MinuteWindow}
       
       def update(self, tick: QuoteTick):
           # 更新当前分钟窗口
           pass
       
       def get_current_bar(self, code: str) -> Bar | None:
           # 返回当前未完成 bar
           pass
   ```

#### 前端实现
同方案 A

---

## 实施步骤（推荐方案 A）

### Phase 1: 后端实时 bar 计算

```python
# service/app/market/realtime_bar.py

from dataclasses import dataclass
from typing import Dict
from ..quote.models import QuoteTick

@dataclass
class MinuteWindow:
    code: str
    minute: str  # HH:MM:00
    ticks: list[QuoteTick]
    
    def to_bar(self) -> dict:
        """转换为 bar（可能未完成）"""
        if not self.ticks:
            return None
        
        self.ticks.sort(key=lambda t: t.time)
        return {
            "time": self.minute,
            "open": self.ticks[0].price,
            "high": max(t.high for t in self.ticks),
            "low": min(t.low for t in self.ticks),
            "close": self.ticks[-1].price,
            "volume": self.ticks[-1].acc_volume,
            "amount": self.ticks[-1].acc_turover,
            "completed": False  # 标记为未完成
        }

class RealtimeBarCache:
    """全局实时 bar 缓存"""
    
    def __init__(self):
        self.windows: Dict[str, MinuteWindow] = {}
        self.last_minute = None
    
    def update(self, tick: QuoteTick):
        """更新 tick"""
        minute = tick.time[:5] + ':00'
        key = f"{tick.code}_{minute}"
        
        # 清理旧分钟
        if self.last_minute and minute > self.last_minute:
            self._clear_old_windows(minute)
        
        # 更新当前分钟
        if key not in self.windows:
            self.windows[key] = MinuteWindow(tick.code, minute, [])
        
        self.windows[key].ticks.append(tick)
        self.last_minute = minute
    
    def _clear_old_windows(self, current_minute: str):
        """清理已完成的分钟窗口"""
        to_remove = [
            k for k, w in self.windows.items()
            if w.minute < current_minute
        ]
        for k in to_remove:
            del self.windows[k]
    
    def get_current_bar(self, code: str) -> dict | None:
        """获取当前未完成 bar"""
        if not self.last_minute:
            return None
        
        key = f"{code}_{self.last_minute}"
        window = self.windows.get(key)
        return window.to_bar() if window else None

# 全局实例
realtime_bar_cache = RealtimeBarCache()
```

### Phase 2: 修改 router 添加实时端点

```python
# service/app/market/router.py

@router.get("/bars/realtime")
def get_realtime_bars(
    code: str,
    trade_date: str,
    start_time: str | None = None,
    end_time: str | None = None
) -> dict:
    """查询实时 K 线数据（包含当前未完成 bar）
    
    Returns:
        {
            "code": "600519",
            "trade_date": "20260911",
            "bars": [
                {time, open, high, low, close, volume, amount, completed: true},
                ...
                {time, open, high, low, close, volume, amount, completed: false}  # 当前未完成
            ],
            "total": 242
        }
    """
    from .bar_storage import BarStorage
    from .realtime_bar import realtime_bar_cache
    
    storage = BarStorage()
    
    # 查询已完成的 bar
    bars_df = storage.query_bars(code, trade_date, start_time, end_time)
    bars = bars_df.to_dict('records') if not bars_df.empty else []
    
    # 标记已完成
    for bar in bars:
        bar['completed'] = True
    
    # 添加当前未完成 bar
    current_bar = realtime_bar_cache.get_current_bar(code)
    if current_bar and current_bar['time'] >= (start_time or "09:15:00"):
        bars.append(current_bar)
    
    return {
        "code": code,
        "trade_date": trade_date,
        "bars": bars,
        "total": len(bars)
    }
```

### Phase 3: 集成到 quote 流

```python
# service/app/quote/source.py 或 streaming_bar_aggregator.py

# 在 tick 流中更新缓存
async def process_tick(tick: QuoteTick):
    # 现有逻辑...
    
    # 更新实时 bar 缓存
    from app.market.realtime_bar import realtime_bar_cache
    realtime_bar_cache.update(tick)
```

### Phase 4: 前端实时刷新

```typescript
// frontend/components/StockChart.tsx

export default function StockChart({ code, tradeDate, bars, height = 400 }: StockChartProps) {
  const [chartData, setChartData] = useState<any[]>([]);
  
  // 定时刷新
  useEffect(() => {
    const fetchBars = async () => {
      try {
        const res = await fetch(`/api/market/bars/realtime?code=${code}&trade_date=${tradeDate}`);
        const data = await res.json();
        
        const formatted = data.bars.map((bar: any) => ({
          time: `${tradeDate.slice(0,4)}-${tradeDate.slice(4,6)}-${tradeDate.slice(6,8)} ${bar.time}`,
          open: bar.open,
          high: bar.high,
          low: bar.low,
          close: bar.close,
        }));
        
        setChartData(formatted);
      } catch (err) {
        console.error('获取实时 K 线失败:', err);
      }
    };
    
    // 立即获取一次
    fetchBars();
    
    // 每 2 秒刷新
    const interval = setInterval(fetchBars, 2000);
    
    return () => clearInterval(interval);
  }, [code, tradeDate]);
  
  // 图表渲染逻辑...
}
```

---

## 时间轴统一方案

### 问题
- 当前只显示有数据的部分
- 用户期望：全天时间轴统一，空白部分不显示 bar

### 解决
```typescript
// Lightweight Charts 配置
chart.applyOptions({
  timeScale: {
    rightOffset: 10,
    barSpacing: 6,
    minBarSpacing: 2,
    fixLeftEdge: true,
    fixRightEdge: false,
  }
});

// 设置可见范围（需要 chart 实例创建后）
chart.timeScale().setVisibleRange({
  from: new Date(`${tradeDate.slice(0,4)}-${tradeDate.slice(4,6)}-${tradeDate.slice(6,8)} 09:30:00`).getTime() / 1000,
  to: new Date(`${tradeDate.slice(0,4)}-${tradeDate.slice(4,6)}-${tradeDate.slice(6,8)} 15:00:00`).getTime() / 1000,
});
```

---

## 性能优化

### 后端
1. **限制实时缓存大小**
   - 只保留最近 5 分钟的窗口
   - 旧数据已持久化到 DuckDB

2. **增量计算**
   - 当前 bar 只需计算最新 tick
   - 复用已有 OHLC

### 前端
1. **智能刷新**
   - 回放模式：按回放速度调整刷新间隔
   - 实盘模式：固定 2 秒刷新
   - 暂停时停止刷新

2. **图表更新优化**
   - 使用 `update()` 而不是 `setData()`
   - 只更新最后一根 bar

---

## 测试清单

- [ ] 后端返回当前未完成 bar
- [ ] 前端每 2 秒刷新 K 线
- [ ] 当前 bar 随 tick 动态变化
- [ ] 分钟结束时 bar 标记为 completed
- [ ] X 轴范围固定 09:30-15:00
- [ ] 回放速度调整时刷新间隔适配
- [ ] 暂停时停止刷新

---

## 相关 Issues

- #34: 行情走势数据层与图表
- #33: 监控看板重构

**状态**: 📝 设计文档  
**下一步**: 实施 Phase 1-4

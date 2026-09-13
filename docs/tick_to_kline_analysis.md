# Tick 流式处理与 K 线生成分析报告

**日期**: 2026-09-13 23:30  
**问题**: tick 流式处理时，是否推送给 K 线生成引擎？

---

## 🔍 核心发现

### ❌ 当前状态：**没有实时推送**

**问题**: `_consume_tick()` 中**未调用** K 线聚合引擎

**证据**: `service/app/main.py:77-106`
```python
def _consume_tick(tick) -> None:
    """单个 tick 的处理"""
    
    # ✅ 1. 报警引擎
    for alert in state.quote_engine.evaluate(tick):
        state.bus.publish(alert)
    
    # ✅ 2. 快照缓存
    _mkt.tick_cache.update(tick)
    
    # ✅ 3. 集合竞价涨停
    update_auction_limit(tick)
    
    # ✅ 4. 题材引擎
    if _sector.sector_engine is not None:
        _sector.sector_engine.process(tick)
    
    # ❌ 5. K 线聚合引擎 - 缺失！
    # realtime_bar_cache.update(tick)  # 未调用
```

---

## 📊 现有架构分析

### 当前 Tick 消费流程
```
CSV/Live Stream
    ↓
QuoteControl._run()
    ↓
_consume_tick(tick)
    ├─→ ✅ quote_engine.evaluate(tick)    [报警引擎]
    ├─→ ✅ tick_cache.update(tick)        [快照缓存]
    ├─→ ✅ update_auction_limit(tick)     [集合竞价]
    └─→ ✅ sector_engine.process(tick)    [题材引擎]
    
    ❌ realtime_bar_cache.update(tick)     [K线聚合 - 缺失]
```

### K 线数据来源

#### 方式 1: 查询历史数据（当前使用）
```
前端请求 /market/bars
    ↓
BarStorage.query_bars(code, trade_date)
    ↓
DuckDB 数据库
    ├─ /nas/qsg_monitor/bars/20260911.duckdb
    └─ 表: bars_{code}
```

**特点**:
- ✅ 数据完整（从完整 CSV 聚合）
- ❌ 不实时（需要事先聚合）
- ❌ 回放时无法实时生成

#### 方式 2: 实时内存缓存（已实现但未连接）
```
realtime_bar_cache.update(tick)  # 未被调用
    ↓
MinuteWindow 聚合
    ↓
内存缓存（未完成的分钟 bar）
```

**特点**:
- ✅ 实时聚合
- ✅ 内存高效（只保留当前分钟）
- ❌ 未连接到 tick 流

---

## 🏗️ 已有但未使用的组件

### 1. RealtimeBarCache（已实现）
**文件**: `service/app/market/realtime_bar.py`

**功能**:
```python
class RealtimeBarCache:
    """实时 K 线缓存（分钟级）"""
    
    def update(self, tick: QuoteTick):
        """接收 tick 并聚合到分钟窗口"""
        minute = tick.time[:5] + ":00"
        
        # 获取或创建窗口
        key = f"{tick.code}_{minute}"
        if key not in self.windows:
            self.windows[key] = MinuteWindow(tick.code, minute)
        
        self.windows[key].add_tick(tick)
    
    def get_current_bar(self, code: str) -> dict:
        """获取当前未完成的 bar"""
        ...
```

**状态**: ✅ 已实现，❌ 未连接

### 2. MinuteWindow（已实现）
```python
class MinuteWindow:
    """分钟聚合窗口"""
    
    def add_tick(self, tick: QuoteTick):
        """添加 tick 到窗口"""
        self.ticks.append(tick)
        
        # 更新 OHLC
        if not self.open:
            self.open = tick.price
        self.high = max(self.high, tick.price)
        self.low = min(self.low, tick.price) if self.low else tick.price
        self.close = tick.price
        
        # 累计成交量和成交额
        self.volume += tick.acc_volume
        self.amount += tick.acc_turover
    
    def to_bar(self) -> dict:
        """转换为 bar 字典"""
        return {
            "code": self.code,
            "time": self.minute,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "amount": self.amount,
        }
```

**状态**: ✅ 已实现，❌ 未使用

### 3. StreamingBarAggregator（已设计）
**文件**: `service/app/market/streaming_bar_aggregator.py`

**设计**:
```python
class StreamingBarAggregator:
    """统一的流式 Bar 聚合器（实盘 + 回放共用）"""
    
    # 三段式结构：
    # ① TickSource（数据源）
    # ② Aggregator（聚合逻辑）
    # ③ BarSink（输出目标）
```

**状态**: ✅ 已设计，❌ 未集成

---

## 🔴 问题影响

### 1. 回放时 K 线不实时生成
**现象**: 
- 回放时前端无法看到逐步生成的 K 线
- 必须使用事先聚合好的历史数据

**原因**:
- tick 流未推送给 K 线聚合器
- 只能查询预先生成的数据库

### 2. 实时模式下 K 线延迟
**现象**:
- 实时行情下 K 线更新不及时
- 需要定期批量查询

**原因**:
- 缺少 tick → bar 的实时通道
- 依赖外部数据源

### 3. 内存缓存未利用
**现象**:
- `RealtimeBarCache` 组件闲置
- 内存中没有当前分钟的 bar

**原因**:
- `realtime_bar_cache.update(tick)` 从未被调用

---

## ✅ 修复方案

### 方案 1: 最小改动（推荐）

**修改**: `service/app/main.py`

```python
def _consume_tick(tick) -> None:
    """单个 tick 的处理"""
    from .market import state as _mkt
    from .market.auction import update_auction_limit
    from .market.realtime_bar import realtime_bar_cache  # 新增
    from .sector import state as _sector

    # 1. 报警引擎
    try:
        for alert in state.quote_engine.evaluate(tick):
            state.bus.publish(alert)
    except Exception:
        pass
    
    # 2. 快照缓存
    try:
        _mkt.tick_cache.update(tick)
    except Exception:
        pass
    
    # 3. 集合竞价涨停
    try:
        update_auction_limit(tick)
    except Exception:
        pass
    
    # 4. 题材引擎
    if _sector.sector_engine is not None:
        try:
            _sector.sector_engine.process(tick)
        except Exception:
            pass
    
    # 5. K 线聚合（新增）✅
    try:
        realtime_bar_cache.update(tick)
    except Exception:
        pass
```

**优点**:
- ✅ 改动最小（1 行导入 + 4 行代码）
- ✅ 立即生效
- ✅ 兼容现有架构

**工作量**: 5 分钟

---

### 方案 2: 完整集成（理想）

**步骤**:

1. **连接 tick 流到聚合器**（方案 1）

2. **添加分钟完成事件**
   ```python
   class RealtimeBarCache:
       def update(self, tick):
           minute = tick.time[:5] + ":00"
           
           # 检测分钟切换
           if self.current_minute and minute > self.current_minute:
               # 发布完成的 bar
               self._publish_completed_bars(self.current_minute)
               self._clear_old_windows(minute)
   ```

3. **持久化到 DuckDB**
   ```python
   def _publish_completed_bars(self, minute: str):
       """分钟完成时持久化"""
       from .bar_storage import BarStorage
       storage = BarStorage()
       
       for key, window in self.windows.items():
           if window.minute == minute:
               bar = window.to_bar()
               storage.append_bar(bar)
   ```

4. **SSE 推送给前端**
   ```python
   from .memory_bar_store import memory_bar_store
   
   def _publish_completed_bars(self, minute: str):
       for key, window in self.windows.items():
           if window.minute == minute:
               bar = window.to_bar()
               # 推送给订阅的前端
               memory_bar_store.publish({
                   "code": bar["code"],
                   "bar": bar,
                   "completed": True
               })
   ```

**优点**:
- ✅ 实时 K 线生成
- ✅ 自动持久化
- ✅ SSE 推送给前端

**工作量**: 2-3 小时

---

## 📈 预期效果

### 修复前
```
Tick 流 → [报警、快照、竞价、题材]
           ❌ K 线聚合（缺失）

前端查询 K 线 → DuckDB 历史数据
                 ❌ 回放时无法实时生成
```

### 修复后
```
Tick 流 → [报警、快照、竞价、题材、✅ K线聚合]
           ↓
       RealtimeBarCache (内存)
           ↓
       分钟完成 → DuckDB 持久化
                  ↓
              SSE 推送前端
```

**效果**:
1. ✅ 回放时 K 线实时生成
2. ✅ 实时模式下 K 线即时更新
3. ✅ 前端可订阅 bar 更新事件
4. ✅ 内存缓存得到利用

---

## 🎯 建议行动

### 立即修复（5分钟）
1. 修改 `service/app/main.py`
2. 添加 `realtime_bar_cache.update(tick)`
3. 重启服务
4. 测试回放 K 线实时生成

### 完整优化（2-3小时）
5. 添加分钟完成事件
6. 持久化到 DuckDB
7. SSE 推送给前端
8. 前端订阅实时更新

---

## 📝 相关文件

### 需要修改
- `service/app/main.py` - 添加 K 线聚合调用

### 已有但未用
- `service/app/market/realtime_bar.py` - RealtimeBarCache
- `service/app/market/streaming_bar_aggregator.py` - StreamingBarAggregator
- `service/app/market/memory_bar_store.py` - SSE 消息队列

### 前端集成
- `frontend/components/StockChart.tsx` - K 线图表组件
- 可添加 SSE 订阅实时更新

---

## ✅ 结论

**回答原问题**: 

❌ **没有推送给 K 线生成引擎**

**原因**: 
- `_consume_tick()` 中缺少 `realtime_bar_cache.update(tick)` 调用

**影响**:
1. 回放时 K 线无法实时生成
2. 实时模式下 K 线更新延迟
3. 已实现的内存缓存闲置

**修复**:
- 添加 1 行导入 + 4 行代码
- 工作量: 5 分钟
- 立即生效

**建议**:
- 立即修复（方案 1）
- 后续完善（方案 2）

---

**这是一个明显的遗漏，应立即修复！**

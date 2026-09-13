# RealtimeBarCache 性能分析与优化报告

**日期**: 2026-09-13 23:45  
**问题**: RealtimeBarCache 能否支撑高吞吐量 tick 处理？

---

## 🎯 性能需求

### 场景分析

#### 场景 1: 实时行情
- **吞吐量**: 5,000 tick/秒
- **活跃股票**: 1,000-2,000 只
- **持续时间**: 4 小时（交易时间）

#### 场景 2: 加速回放（10倍速）
- **吞吐量**: 50,000 tick/秒
- **全市场**: 5,000 只股票
- **持续时间**: 24 分钟（4小时 ÷ 10）

#### 场景 3: 极速回放
- **吞吐量**: 100,000-200,000 tick/秒
- **全市场**: 5,000 只股票
- **持续时间**: 1-2 分钟

---

## 🔍 当前实现分析

### 核心代码
```python
class RealtimeBarCache:
    def __init__(self):
        self.windows: Dict[str, MinuteWindow] = {}
        self.lock = threading.RLock()  # ⚠️ 线程锁
    
    def update(self, tick: QuoteTick):
        """更新 tick"""
        minute = tick.time[:5] + ":00"
        
        with self.lock:  # ⚠️ 全局锁
            # 检测分钟切换
            if self.current_minute and minute > self.current_minute:
                self._clear_old_windows(minute)
            
            # 获取或创建窗口
            key = f"{tick.code}_{minute}"
            if key not in self.windows:
                self.windows[key] = MinuteWindow(tick.code, minute)
            
            # 添加 tick
            self.windows[key].add_tick(tick)
```

### 性能瓶颈识别

#### 🔴 严重问题

##### 1. 全局锁竞争（Critical）
```python
with self.lock:  # ⚠️ 所有 tick 串行处理
    self.windows[key].add_tick(tick)
```

**问题**:
- 每个 tick 都需要获取全局锁
- 5,000 tick/秒 → 每 200μs 一次锁竞争
- 多个消费者无法并行

**影响**:
- **吞吐量**: 受限于单线程
- **延迟**: 锁等待时间累积
- **扩展性**: 无法并行处理

**性能估算**:
```
单次 update() 操作：
  - 锁获取: 1-5 μs
  - 字典查找: 0.1 μs
  - 窗口创建: 1 μs (偶尔)
  - add_tick(): 2-5 μs
  - 锁释放: 1 μs
  
总计: 5-15 μs/tick

理论最大吞吐:
  - 1,000,000 μs / 15 μs = 66,666 tick/秒
  
实际吞吐（考虑上下文切换）:
  - 约 30,000-50,000 tick/秒
```

**结论**: ⚠️ **实时行情可以，加速回放吃紧**

---

##### 2. 同步阻塞（Critical）
```python
def _consume_tick(tick):
    # 同步调用，阻塞主循环
    realtime_bar_cache.update(tick)  # ⚠️ 阻塞
```

**问题**:
- K 线聚合阻塞 tick 流
- 影响其他消费者（快照、题材、报警）

**影响**:
- tick 流暂停
- 回放速度受限
- 系统吞吐下降

---

##### 3. 分钟切换时 GC（Medium）
```python
def _clear_old_windows(self, current_minute):
    """清理旧窗口"""
    to_remove = [
        k for k, w in self.windows.items()
        if w.minute < current_minute
    ]
    
    for k in to_remove:
        del self.windows[k]
    
    # 强制 GC
    if len(to_remove) > 100:
        import gc
        gc.collect()  # ⚠️ 阻塞 10-100ms
```

**问题**:
- 每分钟触发一次大清理
- 可能删除 5,000 个窗口
- 强制 GC 阻塞主循环

**影响**:
- 每分钟卡顿 10-100ms
- 回放节奏不平滑

---

#### 🟡 中等问题

##### 4. 字符串拼接（Medium）
```python
key = f"{tick.code}_{minute}"  # ⚠️ 每次都拼接
```

**问题**:
- 5,000 tick/秒 × 字符串拼接
- 内存分配和 GC 压力

**影响**:
- 小幅降低吞吐（5-10%）

---

##### 5. 列表排序（Low）
```python
def to_bar(self):
    self.ticks.sort(key=lambda t: t.time)  # ⚠️ O(n log n)
```

**问题**:
- 每次 to_bar() 都排序
- 虽然只有 20 个 tick，但频繁调用

**影响**:
- 影响查询延迟（轻微）

---

## 🟢 优势

### 1. 内存优化 ✅
```python
MAX_TICKS = 20  # 每个窗口最多 20 tick

内存占用：
- 5,000 股 × 20 tick × 200 字节 = 20MB
- 实际运行时 < 5MB（只有活跃股票）
```

**结论**: 内存占用合理

### 2. 自动清理 ✅
```python
# 分钟切换时自动清理旧窗口
if minute > self.current_minute:
    self._clear_old_windows(minute)
```

**结论**: 不会内存泄漏

### 3. 缓存优化 ✅
```python
_cached_bar: Optional[dict] = None
_cache_valid: bool = False
```

**结论**: 避免重复计算

---

## 📊 性能测试估算

### 测试场景

| 场景 | 吞吐量 | 当前实现 | 结论 |
|------|--------|----------|------|
| 实时行情 | 5K/s | ✅ 可以 | 30-50K/s 上限 |
| 10倍回放 | 50K/s | ⚠️ 吃紧 | 接近上限 |
| 极速回放 | 100-200K/s | ❌ 不行 | 超出能力 |

### GIL 影响

**Python GIL（全局解释器锁）**:
- 即使多线程，也是单核串行
- threading.RLock 无法利用多核

**实际吞吐受限于**:
1. 单核 CPU 性能
2. GIL 释放频率
3. 锁竞争开销

---

## ✅ 优化方案

### 方案 1: 异步化（推荐，1小时）

#### 核心思路
**将 K 线聚合放到后台线程，不阻塞主循环**

#### 实现
```python
import asyncio
from queue import Queue
from threading import Thread

class AsyncRealtimeBarCache:
    def __init__(self):
        self.queue = Queue(maxsize=10000)  # 缓冲队列
        self.cache = RealtimeBarCache()
        self.worker = Thread(target=self._process_loop, daemon=True)
        self.worker.start()
    
    def update(self, tick: QuoteTick):
        """非阻塞提交（主线程）"""
        try:
            self.queue.put_nowait(tick)  # 不阻塞
        except:
            pass  # 队列满时丢弃（降级策略）
    
    def _process_loop(self):
        """后台处理（工作线程）"""
        while True:
            tick = self.queue.get()
            self.cache.update(tick)  # 真正的聚合
```

**优点**:
- ✅ 主循环不阻塞
- ✅ tick 流不受影响
- ✅ 降级策略（队列满时丢弃）

**缺点**:
- ⚠️ 延迟增加（队列堆积）
- ⚠️ 可能丢失 tick（队列满）

**适用**:
- 实时行情 ✅
- 10倍回放 ✅
- 极速回放 ⚠️（可能丢tick）

---

### 方案 2: 分片锁（高级，2小时）

#### 核心思路
**按股票代码分片，降低锁竞争**

#### 实现
```python
class ShardedBarCache:
    def __init__(self, shards=16):
        self.shards = [RealtimeBarCache() for _ in range(shards)]
        self.shard_count = shards
    
    def _get_shard(self, code: str) -> RealtimeBarCache:
        """按 code 哈希选择分片"""
        shard_id = hash(code) % self.shard_count
        return self.shards[shard_id]
    
    def update(self, tick: QuoteTick):
        """分片更新"""
        shard = self._get_shard(tick.code)
        shard.update(tick)  # 只锁当前分片
```

**优点**:
- ✅ 降低锁竞争（16倍）
- ✅ 理论吞吐 × 16
- ✅ 不丢tick

**缺点**:
- ⚠️ 实现复杂
- ⚠️ 查询需要遍历分片

**适用**:
- 实时行情 ✅
- 10倍回放 ✅
- 极速回放 ✅

---

### 方案 3: 批量聚合（极限优化，3小时）

#### 核心思路
**累积 tick 批量处理，减少锁开销**

#### 实现
```python
class BatchBarCache:
    def __init__(self, batch_size=100):
        self.buffer = []
        self.batch_size = batch_size
        self.cache = RealtimeBarCache()
    
    def update(self, tick: QuoteTick):
        """累积 tick"""
        self.buffer.append(tick)
        
        # 达到批次大小，批量处理
        if len(self.buffer) >= self.batch_size:
            self._flush()
    
    def _flush(self):
        """批量处理"""
        with self.cache.lock:  # 只获取一次锁
            for tick in self.buffer:
                # 无锁操作
                self.cache._update_no_lock(tick)
        
        self.buffer.clear()
```

**优点**:
- ✅ 锁开销 ÷ 100
- ✅ 吞吐量大幅提升
- ✅ 不丢tick

**缺点**:
- ⚠️ 延迟增加（批次累积）
- ⚠️ 内存占用增加

**适用**:
- 极速回放 ✅

---

### 方案 4: 无锁设计（终极方案，1周）

#### 核心思路
**使用无锁数据结构或消息队列**

#### 实现选项
1. **lockfree 库**: 无锁队列、哈希表
2. **单生产者模式**: 确保只有一个线程写入
3. **Actor 模式**: 每个窗口独立 actor

**优点**:
- ✅ 最高吞吐
- ✅ 最低延迟
- ✅ 完美扩展

**缺点**:
- ⚠️ 实现复杂
- ⚠️ 调试困难

**适用**:
- 所有场景 ✅

---

## 🎯 推荐方案

### 立即实施（今天）
**方案 1: 异步化**
- 工作量: 1 小时
- 效果: 不阻塞主循环
- 适用: 实时 + 10倍回放

### 短期优化（本周）
**方案 2: 分片锁**
- 工作量: 2 小时
- 效果: 吞吐提升 10-16 倍
- 适用: 所有场景

### 长期优化（1个月）
**方案 4: 无锁设计**
- 工作量: 1 周
- 效果: 极限性能
- 适用: 生产环境

---

## 📝 实施代码

### 方案 1: 异步化（立即可用）

```python
# service/app/market/async_bar_cache.py

import threading
from queue import Queue, Full
from ..quote.models import QuoteTick
from .realtime_bar import realtime_bar_cache

class AsyncBarAggregator:
    """异步 Bar 聚合器（不阻塞主循环）"""
    
    def __init__(self, max_queue_size=10000):
        self.queue = Queue(maxsize=max_queue_size)
        self.worker = threading.Thread(target=self._process_loop, daemon=True)
        self.worker.start()
        self.dropped_count = 0
    
    def update(self, tick: QuoteTick):
        """非阻塞提交（主线程调用）"""
        try:
            self.queue.put_nowait(tick)
        except Full:
            # 队列满时丢弃（降级策略）
            self.dropped_count += 1
            if self.dropped_count % 1000 == 0:
                import logging
                logging.warning(f"Bar aggregator queue full, dropped {self.dropped_count} ticks")
    
    def _process_loop(self):
        """后台聚合（工作线程）"""
        while True:
            tick = self.queue.get()
            try:
                realtime_bar_cache.update(tick)
            except Exception as e:
                import logging
                logging.exception(f"Bar aggregation failed: {e}")
    
    def get_stats(self) -> dict:
        """获取统计信息"""
        return {
            "queue_size": self.queue.qsize(),
            "dropped_count": self.dropped_count,
            **realtime_bar_cache.get_stats()
        }

# 全局单例
async_bar_aggregator = AsyncBarAggregator()
```

**修改 main.py**:
```python
def _consume_tick(tick) -> None:
    from .market.async_bar_cache import async_bar_aggregator
    
    # ... 其他处理 ...
    
    try:
        async_bar_aggregator.update(tick)  # 非阻塞
    except Exception:
        pass
```

---

## 📊 性能对比

### 当前实现 vs 优化方案

| 指标 | 当前实现 | 方案1(异步) | 方案2(分片) | 方案4(无锁) |
|------|---------|------------|------------|------------|
| **主循环阻塞** | 是 | 否 | 是 | 否 |
| **吞吐量** | 30-50K/s | 无上限* | 500K/s | 1M+/s |
| **延迟** | 5-15μs | 100μs-1ms | 5-15μs | 1-5μs |
| **丢tick风险** | 无 | 有(队列满) | 无 | 无 |
| **实现复杂度** | 简单 | 简单 | 中等 | 高 |
| **工作量** | - | 1小时 | 2小时 | 1周 |

*注: 方案1 主循环不阻塞，但后台处理仍受限于 30-50K/s

---

## ✅ 结论

### 当前实现评估

#### 实时行情（5K/s）
✅ **完全胜任**
- 吞吐充足（30-50K/s 上限）
- 延迟可接受（5-15μs）
- 无需优化

#### 加速回放（50K/s）
⚠️ **接近上限**
- 吞吐接近极限
- 可能阻塞主循环
- 建议优化（方案1）

#### 极速回放（100-200K/s）
❌ **无法支撑**
- 超出能力
- 严重阻塞主循环
- 必须优化（方案2或4）

### 阻塞问题

🔴 **严重问题**: 同步调用阻塞主循环

**影响**:
- tick 流暂停
- 其他消费者等待
- 回放速度受限

**解决**: 方案1（异步化）立即实施

---

## 🎯 行动建议

### 立即（今天晚上）
1. ✅ 修复 K 线聚合缺失（已完成）
2. 🔴 **实施方案1（异步化）** - 解除主循环阻塞
   - 工作量: 1 小时
   - 优先级: P0（Critical）

### 短期（本周）
3. 🟡 实施方案2（分片锁）- 提升吞吐
   - 工作量: 2 小时
   - 优先级: P1（High）

### 测试验证
4. 性能测试
   - 实时: 5K tick/s 持续 1 小时
   - 10倍回放: 50K tick/s
   - 极速回放: 100K tick/s

---

**当前 RealtimeBarCache 可以支撑实时行情，但无法支撑加速回放。必须立即异步化，避免阻塞主循环。**

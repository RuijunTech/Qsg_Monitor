# 实时 Bar 推送架构设计（轻量级方案）

## 问题分析

### 当前困境
1. **实时 bar 缓存**复杂，调试耗时
2. **前端轮询**效率低，延迟高
3. 需要**一写多读**的内存数据结构
4. 要保持**轻量**，不引入 Rust

### 核心需求
- 实时计算 Bar/Signal
- 一写多读（多个前端用户）
- 前端自动更新（< 10ms 延迟）
- 轻量级方案（纯 Python）

---

## 推荐方案：Redis + SSE

### 架构图

```
┌─────────────┐
│  Tick 流    │
│ (回放/实盘) │
└──────┬──────┘
       │
       ▼
┌─────────────────┐
│ Bar 聚合器      │  每分钟结束时
│ (StreamingBar)  │  ────────────►  Redis
└─────────────────┘                  │
                                     │ List: bars:{code}
                                     │ Hash: current_bar:{code}
                                     │ PubSub: bar_updates
                                     │
        ┌────────────────────────────┴────────────────┐
        │                                              │
        ▼                                              ▼
  ┌──────────┐                                   ┌──────────┐
  │ SSE 推送 │ ──────> 前端 A                    │ REST API │
  │ /events  │                                   │ /bars    │
  └──────────┘ ──────> 前端 B                    └──────────┘
               ──────> 前端 C
```

---

## 技术选型

### Redis（内存数据库）

**数据结构**：
```redis
# 已完成的 bar（List）
LPUSH bars:000070:20260911 '{"time":"09:30:00","open":15.85,...}'

# 当前未完成 bar（Hash）
HSET current_bar:000070 time "09:31:00"
HSET current_bar:000070 open "16.01"
HSET current_bar:000070 high "16.25"
HSET current_bar:000070 close "16.18"

# Pub/Sub 通知
PUBLISH bar_updates '{"code":"000070","time":"09:31:00","completed":false}'
```

**优势**：
- 成熟稳定（1500万+ 用户）
- 内存占用低（< 100MB for 5000 stocks × 240 bars）
- 支持持久化（AOF/RDB）
- 单机性能 100K ops/s

### SSE（Server-Sent Events）

**前端代码**：
```typescript
const eventSource = new EventSource('/api/market/events');

eventSource.addEventListener('bar_update', (e) => {
  const bar = JSON.parse(e.data);
  updateChart(bar);  // 实时更新图表
});
```

**后端代码**：
```python
@router.get("/events")
async def stream_events(request: Request):
    async def event_generator():
        pubsub = redis_client.pubsub()
        await pubsub.subscribe('bar_updates')
        
        async for message in pubsub.listen():
            if message['type'] == 'message':
                yield f"event: bar_update\ndata: {message['data']}\n\n"
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream"
    )
```

**优势**：
- 浏览器原生支持
- 自动重连
- 单向推送（适合我们的场景）
- 比 WebSocket 更轻量

---

## 实施方案

### Phase 1: Redis 集成

```python
# service/app/market/redis_bar_storage.py

import redis.asyncio as redis
import json
from typing import Optional

class RedisBarStorage:
    def __init__(self, redis_url: str = "redis://localhost:6379/0"):
        self.redis = redis.from_url(redis_url)
    
    async def save_completed_bar(self, code: str, trade_date: str, bar: dict):
        """保存已完成的 bar"""
        key = f"bars:{code}:{trade_date}"
        await self.redis.lpush(key, json.dumps(bar))
        
        # 发布通知
        await self.redis.publish(
            'bar_updates',
            json.dumps({
                'code': code,
                'trade_date': trade_date,
                'bar': bar,
                'completed': True
            })
        )
    
    async def update_current_bar(self, code: str, bar: dict):
        """更新当前未完成的 bar"""
        key = f"current_bar:{code}"
        await self.redis.hset(key, mapping=bar)
        
        # 发布通知
        await self.redis.publish(
            'bar_updates',
            json.dumps({
                'code': code,
                'bar': bar,
                'completed': False
            })
        )
    
    async def get_current_bar(self, code: str) -> Optional[dict]:
        """获取当前未完成的 bar"""
        key = f"current_bar:{code}"
        data = await self.redis.hgetall(key)
        return {k.decode(): v.decode() for k, v in data.items()} if data else None
    
    async def get_bars(self, code: str, trade_date: str) -> list[dict]:
        """获取所有 bar"""
        key = f"bars:{code}:{trade_date}"
        bars = await self.redis.lrange(key, 0, -1)
        return [json.loads(b) for b in bars]
```

### Phase 2: 集成到 Bar 聚合器

```python
# service/app/market/streaming_bar_aggregator.py

async def _process_tick(self, tick: QuoteTick):
    minute = tick.time[:5] + ':00'
    key = (tick.code, minute)
    
    # 创建或更新窗口
    if key not in self.windows:
        self.windows[key] = MinuteWindow(tick.code, minute)
    
    self.windows[key].add_tick(tick)
    
    # 实时更新 Redis（未完成 bar）
    current_bar = self.windows[key].to_bar()
    await redis_storage.update_current_bar(tick.code, current_bar)
    
    # 检查分钟切换
    if self.last_minute and minute > self.last_minute:
        await self._flush_completed_bars(self.last_minute)

async def _flush_completed_bars(self, completed_minute: str):
    """分钟结束时保存已完成的 bar"""
    to_flush = [(code, m, w) for (code, m), w in self.windows.items() if m == completed_minute]
    
    for code, minute, window in to_flush:
        bar = window.to_bar()
        bar['completed'] = True
        
        # 保存到 Redis
        await redis_storage.save_completed_bar(code, self.trade_date, bar)
        
        # 清理窗口
        del self.windows[(code, minute)]
```

### Phase 3: SSE 推送端点

```python
# service/app/market/router.py

from fastapi import Request
from fastapi.responses import StreamingResponse
import asyncio

@router.get("/events")
async def stream_bar_events(request: Request):
    """SSE 推送 bar 更新"""
    
    async def event_generator():
        pubsub = redis_storage.redis.pubsub()
        await pubsub.subscribe('bar_updates')
        
        try:
            async for message in pubsub.listen():
                # 检查客户端是否断开
                if await request.is_disconnected():
                    break
                
                if message['type'] == 'message':
                    data = message['data'].decode()
                    yield f"event: bar_update\ndata: {data}\n\n"
        
        finally:
            await pubsub.unsubscribe('bar_updates')
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Nginx 禁用缓冲
        }
    )
```

### Phase 4: 前端实时更新

```typescript
// frontend/components/StockChart.tsx

useEffect(() => {
  // 1. 初始加载历史 bar
  fetch(`/api/market/bars?code=${code}&trade_date=${tradeDate}`)
    .then(res => res.json())
    .then(data => setChartData(data.bars));
  
  // 2. 订阅实时更新
  const eventSource = new EventSource('/api/market/events');
  
  eventSource.addEventListener('bar_update', (e) => {
    const update = JSON.parse(e.data);
    
    // 只更新当前股票
    if (update.code !== code) return;
    
    setChartData(prev => {
      const newData = [...prev];
      const existingIndex = newData.findIndex(b => b.time === update.bar.time);
      
      if (existingIndex >= 0) {
        // 更新现有 bar
        newData[existingIndex] = update.bar;
      } else {
        // 添加新 bar
        newData.push(update.bar);
      }
      
      return newData;
    });
  });
  
  return () => {
    eventSource.close();
  };
}, [code, tradeDate]);
```

---

## 性能评估

### 内存占用

**Redis**:
```
5000 stocks × 240 bars/day × 200 bytes/bar = 240MB
+ 5000 current_bars × 200 bytes = 1MB
= 241MB 总内存
```

**实际优化**（只保留最近 3 天）:
```
5000 × 240 × 3 × 200 bytes = 720MB  
压缩后约 300MB
```

### 延迟

- Redis 写入：< 1ms
- Pub/Sub 推送：< 5ms
- SSE 传输：< 5ms
- **端到端延迟：< 10ms** ✅

### 并发能力

- 单机 Redis：10万 ops/s
- SSE 连接：1000+ 并发客户端
- **完全满足需求** ✅

---

## 替代方案

### 方案 B：纯 Python asyncio（无 Redis）

如果不想引入 Redis：

```python
# service/app/market/memory_bar_store.py

import asyncio
from typing import Dict, Set
from collections import defaultdict

class MemoryBarStore:
    """纯 Python 内存 bar 存储 + Pub/Sub"""
    
    def __init__(self):
        self.bars: Dict[str, list] = defaultdict(list)  # {code_date: [bars]}
        self.current_bars: Dict[str, dict] = {}  # {code: current_bar}
        self.subscribers: Set[asyncio.Queue] = set()  # SSE 订阅者队列
    
    async def save_bar(self, code: str, trade_date: str, bar: dict):
        key = f"{code}_{trade_date}"
        self.bars[key].append(bar)
        
        # 通知所有订阅者
        await self._notify(code, bar, completed=True)
    
    async def update_current_bar(self, code: str, bar: dict):
        self.current_bars[code] = bar
        await self._notify(code, bar, completed=False)
    
    async def _notify(self, code: str, bar: dict, completed: bool):
        """通知所有 SSE 订阅者"""
        message = {
            'code': code,
            'bar': bar,
            'completed': completed
        }
        
        dead_queues = set()
        for queue in self.subscribers:
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                dead_queues.add(queue)
        
        # 清理断开的订阅者
        self.subscribers -= dead_queues
    
    def subscribe(self) -> asyncio.Queue:
        """创建新的 SSE 订阅"""
        queue = asyncio.Queue(maxsize=100)
        self.subscribers.add(queue)
        return queue
    
    def unsubscribe(self, queue: asyncio.Queue):
        """取消 SSE 订阅"""
        self.subscribers.discard(queue)

# 全局实例
memory_store = MemoryBarStore()
```

**SSE 端点**：
```python
@router.get("/events")
async def stream_events(request: Request):
    queue = memory_store.subscribe()
    
    async def event_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=30.0)
                    data = json.dumps(message)
                    yield f"event: bar_update\ndata: {data}\n\n"
                
                except asyncio.TimeoutError:
                    # 发送心跳保持连接
                    yield ": keepalive\n\n"
        
        finally:
            memory_store.unsubscribe(queue)
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream"
    )
```

**优势**：
- 零外部依赖
- 更轻量（无 Redis 进程）
- 延迟更低（< 5ms）

**劣势**：
- 不支持持久化（重启丢失数据）
- 单进程（无法水平扩展）

---

## 最终建议

### 当前阶段：方案 B（纯 Python）

**理由**：
1. **最轻量**：零外部依赖
2. **最简单**：100 行代码搞定
3. **满足需求**：延迟 < 5ms
4. **快速上线**：30 分钟完成

### 生产阶段：方案 A（Redis + SSE）

**理由**：
1. **持久化**：数据不丢失
2. **扩展性**：支持多实例
3. **成熟**：生产级方案

---

## 实施计划

### 立即执行（方案 B）

1. **创建 MemoryBarStore**（5 分钟）
2. **集成到 Bar 聚合器**（10 分钟）
3. **添加 SSE 端点**（5 分钟）
4. **前端订阅更新**（10 分钟）

**总时间：30 分钟**

### 未来升级（方案 A）

当需要持久化或多实例时，切换到 Redis：
1. 安装 Redis（1 分钟）
2. 替换 MemoryBarStore 为 RedisBarStorage（10 分钟）
3. 无需修改其他代码

---

**建议：先实施方案 B，快速上线。未来需要时无缝升级到方案 A。**

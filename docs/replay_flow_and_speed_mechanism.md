# 行情回放流程与加速机制梳理

**日期**: 2026-09-13 23:00  
**目的**: 梳理回放选择日期后的完整流程和加速实现机制

---

## 🎯 当前界面布局

### 前端显示（两行）
```
行情模式：[实时 live] [回放 replay]

[选择日期: 20260911 ▼] [倍速: 极速 ▼] [▶ 启动回放]
[⏸ 暂停] [▶ 继续] [快进至: 14:30] [⏩ 快进至]
```

### 加速选项
```javascript
const SPEED_OPTIONS = [
  { label: '极速', value: 0 },      // 全速，不 sleep
  { label: '1x', value: 1 },        // 真实速度
  { label: '2x', value: 2 },        // 2倍速
  { label: '4x', value: 4 },        // 4倍速
  { label: '5x', value: 5 },        // 5倍速
  { label: '10x', value: 10 },      // 10倍速
  { label: '100x', value: 100 },    // 100倍速
];
```

---

## 🔄 完整回放流程

### Step 1: 用户选择日期和倍速
```
用户操作:
  1. 选择日期: 20260911
  2. 选择倍速: 2x (speed=2)
  3. 点击 "▶ 启动回放"
```

**前端代码**: `QuoteModeBar.tsx`
```typescript
const startReplay = () => {
  post('/quote/mode', { 
    mode: 'replay', 
    date: '20260911',  // 用户选择
    speed: 2           // 用户选择
  });
};
```

---

### Step 2: 后端接收模式切换请求

**API**: `POST /quote/mode`

**处理器**: `service/app/quote/router.py`
```python
@router.post("/mode")
async def switch_mode(req: ModeSwitchRequest):
    # req.mode = "replay"
    # req.date = "20260911"
    # req.speed = 2
    
    await ctrl.switch(
        mode="replay", 
        date="20260911", 
        speed=2
    )
```

---

### Step 3: QuoteControl 切换模式

**控制器**: `service/app/quote/control.py`

```python
async def switch(self, mode: str, date: str = "", speed: float = 0.0):
    """运行时热切换模式"""
    
    # 1. 参数验证
    if mode == "replay":
        if not date or len(date) != 8:
            raise ValueError(f"回放日期非法：{date}")
        if speed < 0:
            raise ValueError(f"加速倍率非法：{speed}")
    
    async with self._lock:
        # 2. 停止当前任务
        await self._stop_task()
        
        # 3. 重置快照缓存
        self._reset_cache()
        
        # 4. 加载回放上下文
        if mode == "replay":
            await self._load_replay_context(date)
        
        # 5. 构建数据源
        source, csv_path = self._build_source(mode, date, speed)
        
        # 6. 启动新任务
        self._source = source
        self._task = asyncio.create_task(self._run(source))
        
        # 7. 更新状态
        self._state = QuoteModeState(
            mode=mode, 
            date=date, 
            speed=speed, 
            csv_path=csv_path
        )
```

---

### Step 4: 加载回放上下文

**方法**: `_load_replay_context(trade_date="20260911")`

```python
async def _load_replay_context(self, trade_date: str):
    """加载回放所需的上下文数据"""
    from ..market.context import load_for_trade_date
    
    # 在线程池中执行（避免阻塞事件循环）
    await asyncio.to_thread(load_for_trade_date, trade_date)
```

**具体操作**: `service/app/market/context.py`
```python
def load_for_trade_date(trade_date: str):
    """加载指定交易日的市场上下文"""
    
    # 1. 计算前一交易日
    prev_date = prev_trade_date(trade_date)  # 20260911 → 20260910
    
    # 2. 加载昨日涨停数据
    prev_up_times = load_prev_limit(prev_date)
    # 优先从缓存: /nas/.../prev_limit/20260910.json
    # 降级到 tushare_db: http://127.0.0.1:8000
    
    # 3. 加载股票基本信息
    load_all_stocks()
    
    # 4. 重建题材引擎（可选）
    rebuild_sector_engine(trade_date)
```

---

### Step 5: 构建 CSV 数据源

**方法**: `_build_source(mode="replay", date="20260911", speed=2)`

```python
def _build_source(self, mode: str, date: str, speed: float):
    """构建行情数据源"""
    
    if mode == "replay":
        # 1. 查找 CSV 文件
        csv_path = _find_replay_csv(date, REPLAY_ROOT)
        # 优先级: tick.csv → limit_tick.csv → tick_100k.csv
        
        if not csv_path:
            raise FileNotFoundError(f"回放数据不存在: {date}")
        
        # 2. 创建回放控制器
        replay_ctl = ReplayControl()
        self._replay_ctl = replay_ctl
        
        # 3. 创建回放源
        source = CsvReplayQuoteSource(
            csv_path=csv_path,
            speed=speed,        # 加速倍率
            control=replay_ctl  # 暂停/继续/快进控制
        )
        
        return source, csv_path
    
    elif mode == "live":
        # 实时行情源
        ...
```

**CSV 优先级**:
```python
REPLAY_FILE_CANDIDATES = (
    "tick.csv",         # 优先：全市场（9GB）
    "limit_tick.csv",   # 备选：涨停股票（123MB）
    "tick_100k.csv"     # 测试：前10万条
)
```

---

### Step 6: 启动回放任务

**方法**: `_run(source)`

```python
async def _run(self, source: QuoteSource):
    """消费 tick 流"""
    
    async for tick in source.stream():
        try:
            self._consume(tick)
        except Exception:
            logger.exception("consume 失败")

def _consume(self, tick: QuoteTick):
    """驱动三个下游引擎"""
    
    # 1. 更新 Market 快照
    market_state.tick_cache.update(tick)
    
    # 2. 题材引擎处理
    if market_state.sector_engine:
        market_state.sector_engine.on_tick(tick)
    
    # 3. 报警引擎处理
    if market_state.alert_engine:
        market_state.alert_engine.on_tick(tick)
```

---

### Step 7: CSV 流式回放（核心）

**类**: `CsvReplayQuoteSource`

**文件**: `service/app/quote/csv_replay.py`

```python
class CsvReplayQuoteSource(QuoteSource):
    def __init__(self, csv_path, speed, control):
        self._csv_path = csv_path      # CSV 文件路径
        self._speed = speed            # 加速倍率
        self._control = control        # 暂停/继续/快进控制
    
    async def stream(self) -> AsyncIterator[QuoteTick]:
        """逐行读取 CSV 并流式回放"""
        
        prev_ms: int | None = None
        
        # 1. 打开 CSV 文件（标准库，非 pandas）
        with open(self._csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            
            # 2. 逐行读取
            for row in reader:
                # 3. 解析为 QuoteTick 对象
                tick = parse_tick_row(row)
                if tick is None:  # 跳过重复列头行
                    continue
                
                # 4. 解析时间戳（HH:MM:SS.mmm → 毫秒数）
                cur_ms = parse_tick_time_ms(tick.time)
                
                # 5. 检查暂停状态（阻塞等待）
                if self._control is not None:
                    await self._control.wait_if_paused()
                
                # 6. 按倍速 sleep（核心加速逻辑）
                await self._pace(tick, prev_ms, cur_ms)
                
                if cur_ms is not None:
                    prev_ms = cur_ms
                
                # 7. yield 给消费者
                yield tick
                
                # 8. 检查快进目标（到达后自动暂停）
                if self._control is not None:
                    self._control.reached_seek(cur_ms)
```

---

## ⚡ 加速机制详解

### 核心方法：`_pace()`

```python
async def _pace(self, tick, prev_ms, cur_ms):
    """按配置节奏 sleep"""
    
    # 1. 快进模式：不 sleep（极速）
    if self._control is not None and self._control.is_seeking():
        return
    
    # 2. 加速回放：按 tick 时间差计算 sleep
    if self._speed > 0:
        if prev_ms is not None and cur_ms is not None and cur_ms > prev_ms:
            # 真实时间差（秒）
            real_gap = (cur_ms - prev_ms) / 1000.0
            
            # 加速后的时间差
            sleep_gap = real_gap / self._speed
            
            # 限制最大间隔（避免午休等大间隔）
            await asyncio.sleep(min(sleep_gap, MAX_GAP_SECONDS))
    
    # 3. 固定延迟模式（兼容旧行为）
    elif self._delay > 0:
        await asyncio.sleep(self._delay)
    
    # 4. 极速模式（speed=0）：不 sleep
```

### 加速示例

#### 场景：连续两个 tick
```
tick1.time = "09:30:01.000"  → 34_201_000 ms
tick2.time = "09:30:01.500"  → 34_201_500 ms

真实时间差 = 500 ms = 0.5 秒
```

#### 不同倍速下的 sleep 时间

| 倍速 | speed 值 | sleep 时间 | 效果 |
|------|----------|-----------|------|
| 极速 | 0 | 0 秒 | 不 sleep，全速回放 |
| 1x | 1 | 0.5 秒 | 真实速度 |
| 2x | 2 | 0.25 秒 | 2倍速 |
| 5x | 5 | 0.1 秒 | 5倍速 |
| 10x | 10 | 0.05 秒 | 10倍速 |
| 100x | 100 | 0.005 秒 | 100倍速 |

**公式**:
```
sleep_time = real_gap / speed
```

---

## 🎮 回放控制功能

### 1. 暂停/继续

**前端**:
```typescript
<button onClick={() => post('/quote/pause')}>⏸ 暂停</button>
<button onClick={() => post('/quote/resume')}>▶ 继续</button>
```

**后端**:
```python
class ReplayControl:
    def __init__(self):
        self._resume = asyncio.Event()
        self._resume.set()  # 初始为运行状态
    
    def pause(self):
        """暂停"""
        self._resume.clear()
    
    def resume(self):
        """继续"""
        self._resume.set()
    
    async def wait_if_paused(self):
        """如果暂停，阻塞等待"""
        await self._resume.wait()
```

**流程**:
```
1. 用户点击"暂停"
   ↓
2. POST /quote/pause
   ↓
3. ReplayControl.pause()
   ↓
4. _resume.clear()
   ↓
5. stream() 中的 wait_if_paused() 阻塞
   ↓
6. 回放暂停，不再 yield tick
```

### 2. 快进

**前端**:
```typescript
<input value="14:30" onChange={(e) => setSeekTime(e.target.value)} />
<button onClick={() => post('/quote/seek', { time: '14:30' })}>
  ⏩ 快进至
</button>
```

**后端**:
```python
class ReplayControl:
    def __init__(self):
        self.seek_to_ms: int | None = None
    
    def seek(self, target_ms: int):
        """设置快进目标"""
        self.seek_to_ms = target_ms
        self._resume.set()  # 自动恢复运行（如果暂停）
    
    def is_seeking(self) -> bool:
        """是否正在快进"""
        return self.seek_to_ms is not None
    
    def reached_seek(self, cur_ms: int | None):
        """检查是否到达目标"""
        if self.seek_to_ms is None or cur_ms is None:
            return
        
        if cur_ms >= self.seek_to_ms:
            # 到达目标，清除并自动暂停
            self.seek_to_ms = None
            self._resume.clear()
```

**流程**:
```
1. 用户输入 "14:30"，点击"快进至"
   ↓
2. POST /quote/seek { time: "14:30" }
   ↓
3. 解析为毫秒: 14:30:00.000 → 52_200_000 ms
   ↓
4. ReplayControl.seek(52_200_000)
   ↓
5. stream() 中 is_seeking() 返回 true
   ↓
6. _pace() 不 sleep（极速）
   ↓
7. 快速跳过所有 tick 直到 cur_ms >= 52_200_000
   ↓
8. reached_seek() 检测到达，自动暂停
```

---

## 📊 数据流动图

### 完整数据流
```
CSV 文件 (tick.csv 9GB)
    ↓
csv.DictReader (逐行读取)
    ↓
parse_tick_row(row) → QuoteTick
    ↓
parse_tick_time_ms(tick.time) → cur_ms
    ↓
wait_if_paused() (检查暂停)
    ↓
_pace(tick, prev_ms, cur_ms)
    ├─ is_seeking() → 快进中，不 sleep
    ├─ speed > 0 → sleep((cur_ms - prev_ms) / 1000 / speed)
    └─ speed = 0 → 不 sleep（极速）
    ↓
yield tick
    ↓
_consume(tick)
    ├─→ TickSnapshotCache.update(tick)
    ├─→ SectorEngine.on_tick(tick)
    └─→ AlertEngine.on_tick(tick)
    ↓
reached_seek(cur_ms) (检查快进目标)
    ↓
循环下一个 tick
```

---

## 🔧 关键技术细节

### 1. 时间戳解析
```python
def parse_tick_time_ms(t: str) -> int | None:
    """'HH:MM:SS.mmm' → 毫秒数"""
    # "09:30:01.500" → 9*3600000 + 30*60000 + 1*1000 + 500
    #                → 34_201_500 ms
    
    try:
        hms, _, frac = t.partition(".")
        h, m, s = hms.split(":")
        ms = int(h) * 3600_000 + int(m) * 60_000 + int(s) * 1000
        if frac:
            ms += int(frac.ljust(3, "0")[:3])
        return ms
    except:
        return None
```

### 2. 午休间隔处理
```python
MAX_GAP_SECONDS = 3.0

# 限制最大 sleep 时间
await asyncio.sleep(min(sleep_gap, MAX_GAP_SECONDS))
```

**原因**: 
- 11:30 → 13:00 休市，间隔 1.5 小时
- 如果不限制，2倍速下 sleep 45 分钟
- 限制为 3 秒，避免长时间等待

### 3. 内存优化
```python
# ✅ 使用 csv.DictReader（标准库）
with open(csv_path, newline="", encoding="utf-8") as f:
    reader = csv.DictReader(f)
    for row in reader:  # 逐行读取，不积累内存
        ...

# ❌ 不使用 pandas.read_csv（会一次加载全部）
# df = pd.read_csv(csv_path)  # 9GB 全部加载到内存
```

### 4. 异步控制
```python
# 暂停控制
class ReplayControl:
    _resume = asyncio.Event()
    
    async def wait_if_paused(self):
        await self._resume.wait()  # 暂停时阻塞，不消耗 CPU
```

---

## 📈 性能特征

### 极速模式（speed=0）
- **速度**: 受限于 CPU 和磁盘 I/O
- **吞吐**: 约 10-20万 tick/秒
- **时长**: 9GB 文件约 1-2 分钟
- **用途**: 快速定位、测试

### 真实速度（speed=1）
- **速度**: 按 tick 真实时间差回放
- **时长**: 4小时交易时间 → 4小时回放
- **用途**: 完整复盘、策略回测

### 2-10倍速
- **速度**: 常用倍速
- **时长**: 4小时 → 24分钟（10倍速）
- **用途**: 快速复盘、观察盘面

### 100倍速
- **速度**: 接近极速
- **时长**: 4小时 → 2.4分钟
- **用途**: 快速浏览、数据验证

---

## 🎯 总结

### 回放流程
1. ✅ 用户选择日期 + 倍速
2. ✅ 后端加载上下文（昨日涨停等）
3. ✅ 查找 CSV 文件（优先全市场）
4. ✅ 创建回放源（带控制器）
5. ✅ 逐行读取 CSV（流式处理）
6. ✅ 按倍速 sleep（真实节奏）
7. ✅ yield tick 给消费者
8. ✅ 更新快照、题材、报警

### 加速机制
- **核心**: `sleep_time = real_gap / speed`
- **极速**: speed=0 时不 sleep
- **限制**: 最大间隔 3 秒（避免午休等待）
- **快进**: 临时设为极速，到达目标后暂停

### 优势
1. ✅ 内存稳定（逐行读取，不积累）
2. ✅ 节奏真实（按 tick 时间差）
3. ✅ 控制灵活（暂停/继续/快进）
4. ✅ 性能优秀（异步处理，不阻塞）

### 待优化
1. ⏳ 进度展示（当前时间/总时间百分比）
2. ⏳ 数据预热（常用日期预加载）
3. ⏳ 错误提示（CSV 缺失、解析失败）

---

**回放流程清晰，加速机制合理，无需重大调整。**

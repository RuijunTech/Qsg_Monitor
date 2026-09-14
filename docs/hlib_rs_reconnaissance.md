# hlib_rs 详细梳理（Phase 1 开工前侦察）

**日期**: 2026-09-14  
**目的**: 为 tick/order/index 消费迁移到 Rust（Phase 1）提供 hlib_rs 侧的事实基础  
**结论先行**: hlib_rs 已有 `qsg_bridge`（写共享内存），但 **Signal trait 只有批处理驱动（FactorEngine），无流式驱动**；LiveEngine 用的 `SignalHandler` 是空接口。Phase 1 需在 hlib_rs 侧新增「流式 Signal 驱动」或把 Signal 接入 LiveEngine。

---

## 一、workspace 结构（关键 crate）

| crate | 职责 | 源文件数 |
|-------|------|---------|
| `market_data_types` | 核心数据类型（Tick/Entrust/Transaction/BarData/SignalData/OrderBookDelta） | 15 |
| `signal` | Signal trait + 指标（rsi/sma/macd/bollinger/atr/vwap/obi）+ cpp/python bridge | 36 |
| `event_engine` | 三引擎：FactorEngine（因子生产）/ LiveEngine（实盘）/ BacktestEngine（回测） | 15 |
| `qsg_bridge` | **SignalData → SignalRecord → 共享内存**（已存在！） | 3 |
| `live-cli` | 实盘 CLI（broker 模拟行情 + 引擎装配） | 24 |
| `factor-cli` | 因子生产 CLI（hdf5 加载 → FactorEngine → Parquet） | 17 |
| `backtest-cli` | 回测 CLI | 10 |
| `data_manager` | 数据管理（hdf5/parquet 读写） | 15 |
| `astock_normalizer` | A股行情标准化（on_tick → on_order_book_delta） | 7 |
| `index_composer` | 虚拟指数合成 | 9 |

---

## 二、Signal trait 完整定义（signal crate）

```rust
pub trait Signal: Send {
    fn name(&self) -> &str;
    fn on_tick(&mut self, _tick: &Tick, _ctx: &mut SignalContext) {}
    fn on_entrust(&mut self, _e: &Entrust, _ctx: &mut SignalContext) {}
    fn on_transaction(&mut self, _t: &Transaction, _ctx: &mut SignalContext) {}
    fn on_order_book_delta(&mut self, _delta: &OrderBookDelta, _ctx: &mut SignalContext) {}
    fn on_bar(&mut self, _bar: &BarData, _ctx: &mut SignalContext) {}
    fn on_timer(&mut self, _timer: &TimerEvent, _ctx: &mut SignalContext) {}
    fn on_start(&mut self, _ctx: &mut SignalContext) {}
    fn on_stop(&mut self, _ctx: &mut SignalContext) {}
}
pub trait SignalFactory: Send + Sync { fn create(&self) -> Box<dyn Signal>; }
```

**关键**：6 种行情回调 + 2 个生命周期回调，**有状态 `&mut self`**（用户盘问确认的核心），
信号通过 `SignalContext::emit(SignalData)` 输出。

`SignalContext`：`symbol: &str`、`ts: i64`（纳秒）、`emit()` 推进 `pending: &mut Vec<SignalData>`。

---

## 三、两套引擎（核心分叉）

### 3.1 FactorEngine（因子生产 / 回放，批处理）

`event_engine/src/engine/factor.rs`，`process_symbol_collect()`：

```
on_start
合并所有事件（ticks/entrusts/transactions/deltas/bars/timers）
  按 (ts, type_priority) 排序  ← 全量预加载，一次性排序
逐事件分发 → on_tick/on_entrust/on_transaction/on_order_book_delta/on_bar/on_timer
on_stop（日末 flush）
返回 pending（Vec<SignalData>）
```

特点：
- **数据全量预加载**（`SymbolData` 含 ticks/entrusts/transactions/deltas/bars/timers 六个 Vec）
- **rayon 并行**处理所有 symbol
- **信号输出**：pending → 日末写 hdf5/Parquet（`run_with_store`）
- **非流式**，不适合实时

### 3.2 LiveEngine（实盘，流式）

`event_engine/src/engine/live.rs`：

- 独立线程事件循环，`kanal::bounded` 队列
- `LiveMarketSink.push(LiveMarketEvent)` 由外部（broker 回调）推入 Tick/Bar/OrderBookDelta
- 优先级：risk → execute → signal → strategy
- **已集成 qsg_writer**：`LiveEngineConfig.qsg_writer: Option<Arc<QsgWriter>>`，
  每次 dispatch 后 `write_qsg_signals()` 把新信号写共享内存

**关键 gap**：LiveEngine 的 signal 层用的是 `SignalHandler` trait（`on_tick/on_bar/on_order_book_delta`，
无 emit、无 on_entrust/on_transaction/on_timer），**当前没有任何实现**（空接口，预留）。
Signal trait（因子）与 SignalHandler（实盘）是两套接口，**没有桥接**。

---

## 四、qsg_bridge（已存在的写入集成）

`qsg_bridge/src/lib.rs`：

- `to_records(SignalData) -> Vec<SignalRecord>`：多字段信号展开为 `{name}.{field}`，
  时间戳 `ts / 1_000_000`（纳秒→毫秒）
- `QsgWriter`：`parking_lot::Mutex<SharedMemWriter>`，单槽 + seqlock
- 段名 `/dev/shm/qsg_aggregation`（`shared_memory` crate 的 flink 绝对路径）

**约束**：当前是**单槽 seqlock**（一个最新值覆盖写），与盘问 Q5/Q8 决策的「连续追加存储」冲突，
Phase 1 需改造。

---

## 五、关键数据类型（MDBX → hlib 映射基础）

### Tick（10 档盘口，与 MDBX StockTickData 对齐）

```rust
pub struct Tick {
    pub symbol: String,       // 如 "600000.SH"
    pub data_time: i64,       // 纳秒时间戳
    pub last_price: f64, pub pre_close: f64,
    pub open: f64, pub high: f64, pub low: f64,
    pub high_limit: f64, pub low_limit: f64,
    pub bid_price: [f64; 10], pub ask_price: [f64; 10],
    pub bid_volume: [i64; 10], pub ask_volume: [i64; 10],
    pub volume: i64, pub acc_volume: i64,
    pub turnover: f64, pub acc_turnover: f64,
    pub match_items: u32, pub total_bid_vol: i64, pub total_ask_vol: i64,
}
```

### Entrust（行情侧委托，对应 MDBX order 的委托记录）

```rust
pub struct Entrust {
    pub symbol: String, pub data_time: i64,
    pub order_number: u64,   // 委托号
    pub order_ori_no: u64,   // 被撤委托号（SSE 撤单）
    pub order_kind: EntrustKind,  // 委托/撤单
    pub function_code: u8,   // b'B' 买 / b'S' 卖
    pub price: f64, pub volume: i64,
}
```

### Transaction（行情侧成交，对应 MDBX order 的成交记录）

```rust
pub struct Transaction {
    pub symbol: String, pub data_time: i64,
    pub index: u64,       // 成交序号
    pub bid_order: u64, pub ask_order: u64,  // 买卖委托号
    pub trade_kind: TradeKind, pub bs_flag: BsFlag,
    pub price: f64, pub volume: i64,
}
```

### SignalData（信号输出）

```rust
pub struct SignalData {
    pub name: String, pub symbol: String,
    pub ts_event: i64, pub ts: i64,   // 纳秒
    pub signal_type: SignalType,      // TimeSeries / CrossSectional
    pub values: SmallVec<[(String, f64); 4]>,  // 多值信号
}
```

### BarData（K线）

```rust
pub struct BarData {
    pub symbol: String, pub ts_start: i64, pub ts_end: i64,
    pub open: f64, pub high: f64, pub low: f64, pub close: f64,
    pub volume: f64, pub turnover: f64, pub bar_type: BarType,
}
```

---

## 六、tick→bar 聚合现状（重要）

**hlib_rs 不做 tick→bar 聚合**。bar 数据是**预生成**的：
- 数据源：hdf5 文件（`data_manager::read_bars` → `hdf5_rs::to_bar_data`）
- 回放时 bar 直接作为 `SymbolData.bars` 加载，与 tick 一起排序分发
- `BarCloseSignal`（backtest.rs）只是「监听 bar 收盘」的信号，不是「聚合 tick 成 bar」

**对 Phase 1 的影响**：MDBX 只有 tick（无预生成 bar），tick→bar 聚合需在
qsg-aggregation 侧实现（或复用 hlib 的某种聚合，但当前没有现成的 tick→bar 聚合代码）。

---

## 七、对 Phase 1 的关键结论

### 事实（已确认）

1. ✅ qsg_bridge 已存在：SignalData → SignalRecord → 共享内存（但单槽，需改连续追加）
2. ✅ LiveEngine 已集成 qsg_writer：实时信号可写共享内存（但 SignalHandler 空接口）
3. ✅ Tick 类型与 MDBX StockTickData 字段对齐（10 档 bid/ask）
4. ✅ Entrust/Transaction 与 MDBX order（StepData）有映射关系（需按 StepData.type 区分）
5. ✅ Signal trait 有状态（&mut self），符合盘问决策

### Gap（Phase 1 要解决）

1. ❌ **Signal trait 无流式驱动**：FactorEngine 是批处理，不能实时喂；LiveEngine 的 SignalHandler 空接口，不能跑 Signal trait
2. ❌ **tick→bar 聚合缺失**：MDBX 只有 tick，需在 qsg-aggregation 侧做
3. ❌ **共享内存单槽**：需改连续追加（Phase 1 Task 1.4）
4. ❌ **order 转换规则待定**：StepData.type 枚举语义 → Entrust/Transaction 的映射，需进一步确认（StepData 的 type 是 u8，Entrust/Transaction 的 trade_kind/order_kind 是 enum）

### 建议（已决策：方案 A）

**方案 A（已选定）**：qsg-aggregation 侧实现「流式 Signal 驱动」，复用 hlib 的 `Signal` trait，
但用流式方式喂数据（逐条实时分发，不做全量预加载）。tick→bar 聚合也在 qsg-aggregation 侧做。
hlib_rs 只需暴露 Signal trait + SignalFactory（已存在），不改动 hlib_rs 核心。

**关键依赖问题**（已验证 2026-09-14）：qsg-aggregation 可 path 依赖 hlib_rs 的
`signal` + `market_data_types` crate，编译干净（cargo check 5s，仅 warning）。
- edition 2024（signal）与 2021（qsg）兼容
- workspace 依赖（serde/anyhow/tracing）自动解析到 hlib_rs workspace
- 无循环依赖：signal/market_data_types 不依赖 qsg-aggregation（只有 qsg_bridge 依赖 shared-mem-core）
- 结论：quote-ingest 直接 path 依赖 `signal` + `market_data_types`，无需复制类型定义

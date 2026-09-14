# tick/order/index 消费迁移到 Rust 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 Python backend 的 tick/order/index 逐条消费链路（封板/连板/K线/竞价涨停/报警）迁移到 Rust（qsg-aggregation 消费 MDBX + 喂 hlib_rs + 共享内存输出），Python 退化为 API + 前端。

**Architecture:** qsg-aggregation 新增 `quote-ingest` crate 从 MDBX `read_range` 读数据，转换为 hlib 内部类型后喂 `hlib_rs` 的 `Signal` trait（on_tick/on_entrust/on_transaction/on_bar），hlib signal 内部用增量算法 + 事件判定，输出信号到**连续追加的共享内存序列**（按交易日切分），Python backend 按 send_seq 游标增量读。

**Tech Stack:** Rust（hlib_rs Signal trait、quotedb MDBX 只读、shared_memory crate）、Python/FastAPI（Qsg_Monitor service）、SQLite（先）→ RDS（后）。

**Spec:** 见本文件末尾「附录 A：Shared Understanding 决策记录」+ `docs/data_processing_migration_plan.md`（早期方案，部分结论已被盘问修正，以附录 A 为准）。

## Global Constraints

- 跨 3 仓库：`Qsg_Monitor`（Python）、`qsg-aggregation`（Rust 聚合层）、`hlib_rs`（Rust 信号库，**只读参考，不在此计划内改动**，改动需在 hlib_rs 仓库单独立项联调）。
- 契约变更：**放弃 signal-code-spec 三段式**，统一 hlib `Signal` trait（`on_tick`/`on_entrust`/`on_transaction`/`on_order_book_delta`/`on_bar`/`on_timer`，有状态 `&mut self`）。
- 数据流不变式：喂给 hlib 的 tick/bar 序列在**回放与 live 下逐条一致**（都来自 MDBX，按 RecvIdx/SendIdx 排序），调度器只改节奏不改内容。
- 共享内存：连续追加、按交易日切分、只存日内信号、下游 send_seq 游标增量读。
- 不可变状态（首封时间/一字板/竞价涨停/已生成K线/连板）落 SQLite（后续 RDS）。
- 每个 task 结束于可独立验证的交付物，遵循 TDD（Rust `cargo test` / Python `pytest`）。

---

## 阶段总览与依赖

```
Phase 0  文档 + SQLite 落库（Qsg_Monitor）           ← 无依赖，立即做
Phase 1  quote-ingest crate（qsg-aggregation）       ← 依赖 Phase 0 的接口约定
Phase 2  背压/吞吐测试                                ← 依赖 Phase 1
Phase 3  python backend 改造（Qsg_Monitor）          ← 依赖 Phase 1/2
Phase 4  order 转换 + 封板/连板/K线 signal 落地       ← 依赖 Phase 1，需 hlib_rs 联调
```

**开工前需补侦察的 fact**（executor 在对应 task 前自行查，不阻塞其他 task）：
- hlib `event_engine` 如何驱动 Signal（tick→bar 聚合在哪个 crate、循环入口）。
- hlib `Entrust`/`Transaction` 完整字段定义（`market_data_types/src/entrust.rs`、`transaction.rs`）。
- MDBX `StepData.type` 枚举语义（区分委托/成交）→ 映射到 Entrust/Transaction 的规则。

---

## Phase 0：文档更新 + SQLite 落库（Qsg_Monitor 仓库）

### Task 0.1: 更新 CONTEXT.md 契约描述

**Files:**
- Modify: `CONTEXT.md`（消费契约层 / signal-code-spec 相关段落）
- Modify: `AGENTS.md`（多 agent 协作约定第 4 条「契约先行」）

**Interfaces:**
- 无（文档任务）

- [ ] **Step 1**: 在 `CONTEXT.md` 中找到「消费契约层」词条，把 signal-code-spec 的定位从「唯一耦合点」改为「已废弃，历史参考」。

```markdown
**消费契约层**（已修订 2026-09-14）:
- 信号/策略代码统一遵循 hlib_rs 的 `Signal` trait（on_tick/on_entrust/on_transaction/
  on_order_book_delta/on_bar/on_timer，有状态 &mut self），不再使用 signal-code-spec 三段式。
- signal-code-spec/ 目录保留为历史参考，不再作为契约。
- qsg-aggregation 的 quote-ingest 负责 MDBX 消费 + 喂 hlib + 共享内存输出。
```

- [ ] **Step 2**: 在 `AGENTS.md` 第 4 条「契约先行」更新为：

```markdown
4. **契约**：信号/策略代码遵循 hlib_rs 的 `Signal` trait。signal-code-spec 已废弃。
   数据流不变式：喂 hlib 的 tick/bar 序列回放/live 逐条一致。
```

- [ ] **Step 3**: 提交

```bash
git add CONTEXT.md AGENTS.md
git commit -m "docs: 契约从 signal-code-spec 切换到 hlib Signal trait"
```

### Task 0.2: 不可变状态落库 —— SQLite 表结构

**Files:**
- Create: `service/app/persistence/schema.py`（表结构 DDL）
- Create: `service/tests/test_persistence_schema.py`
- Modify: `service/app/main.py`（lifespan 中调用初始化）

**Interfaces:**
- Produces: `init_immutable_db(db_path: str) -> None`（建表幂等）；后续 Phase 3/4 复用此 schema 写不可变状态。

- [ ] **Step 1**: 写失败测试

```python
# service/tests/test_persistence_schema.py
import sqlite3
from app.persistence.schema import init_immutable_db

def test_init_creates_all_tables(tmp_path):
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    conn = sqlite3.connect(str(db))
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "stock_basic", "daily_limit", "consecutive_board",
        "auction_limit", "seal_event", "kline_bar",
    } <= tables
    conn.close()

def test_init_is_idempotent(tmp_path):
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    init_immutable_db(str(db))  # 不抛异常
```

- [ ] **Step 2**: 运行确认失败

Run: `cd service && .venv/bin/python -m pytest tests/test_persistence_schema.py -v`
Expected: FAIL（`ModuleNotFoundError: app.persistence`）

- [ ] **Step 3**: 实现 schema

```python
# service/app/persistence/schema.py
import sqlite3
from pathlib import Path

DDL = [
    """CREATE TABLE IF NOT EXISTS stock_basic (
        ts_code TEXT PRIMARY KEY, name TEXT, industry TEXT,
        list_status TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS daily_limit (
        trade_date TEXT, ts_code TEXT, limit_type TEXT,
        limit_times INTEGER, close REAL, name TEXT,
        PRIMARY KEY(trade_date, ts_code))""",
    """CREATE TABLE IF NOT EXISTS consecutive_board (
        trade_date TEXT, ts_code TEXT, limit_times INTEGER, stage TEXT,
        PRIMARY KEY(trade_date, ts_code))""",
    """CREATE TABLE IF NOT EXISTS auction_limit (
        trade_date TEXT, ts_code TEXT, bid_p REAL, bid_v INTEGER,
        upper_limit REAL, time TEXT,
        PRIMARY KEY(trade_date, ts_code))""",
    """CREATE TABLE IF NOT EXISTS seal_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_date TEXT, ts_code TEXT, event_type TEXT,
        event_time TEXT, seal_amount REAL, is_one_word INTEGER,
        first_touch_time TEXT, first_seal_time TEXT)""",
    """CREATE TABLE IF NOT EXISTS kline_bar (
        trade_date TEXT, ts_code TEXT, timeframe TEXT, bar_time TEXT,
        open REAL, high REAL, low REAL, close REAL, volume REAL,
        PRIMARY KEY(trade_date, ts_code, timeframe, bar_time))""",
    """CREATE INDEX IF NOT EXISTS idx_seal_event_date
        ON seal_event(trade_date, ts_code)""",
]

def init_immutable_db(db_path: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        for ddl in DDL:
            conn.execute(ddl)
        conn.commit()
    finally:
        conn.close()
```

- [ ] **Step 4**: 运行确认通过

Run: `cd service && .venv/bin/python -m pytest tests/test_persistence_schema.py -v`
Expected: PASS（2 tests）

- [ ] **Step 5**: 提交

```bash
git add service/app/persistence/schema.py service/tests/test_persistence_schema.py
git commit -m "feat: 不可变状态落库 SQLite 表结构"
```

### Task 0.3: lifespan 初始化不可变状态库

**Files:**
- Modify: `service/app/main.py`（lifespan 开头调用 init_immutable_db）
- Create: `service/app/persistence/__init__.py`

**Interfaces:**
- Consumes: `init_immutable_db`（Task 0.2）
- Produces: 服务启动时确保 `/nas/qsg_monitor/state/immutable.db` 就绪

- [ ] **Step 1**: 写测试（验证 lifespan 调用）

```python
# service/tests/test_main_startup.py
import os
from pathlib import Path
from app.main import create_app
from fastapi.testclient import TestClient

def test_startup_creates_immutable_db(tmp_path, monkeypatch):
    db = tmp_path / "immutable.db"
    monkeypatch.setenv("IMMUTABLE_DB", str(db))
    app = create_app()
    with TestClient(app):  # 触发 lifespan startup
        pass
    assert Path(db).exists()
```

- [ ] **Step 2**: 运行确认失败

Run: `cd service && .venv/bin/python -m pytest tests/test_main_startup.py -v`
Expected: FAIL（lifespan 未初始化 db）

- [ ] **Step 3**: 实现

在 `main.py` 的 `lifespan` 函数开头（`from .startup_checks import ...` 之前）加：

```python
from .persistence.schema import init_immutable_db
init_immutable_db(os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"))
```

- [ ] **Step 4**: 运行确认通过

Run: `cd service && .venv/bin/python -m pytest tests/test_main_startup.py -v`
Expected: PASS

- [ ] **Step 5**: 提交

```bash
git add service/app/main.py service/app/persistence/__init__.py service/tests/test_main_startup.py
git commit -m "feat: lifespan 初始化不可变状态库"
```

---

## Phase 1：quote-ingest crate（qsg-aggregation 仓库）

> **已定决策（方案 A）**：流式 Signal 驱动循环在 qsg-aggregation 侧实现（复用 hlib 的 `Signal` trait，但逐条实时分发，不做全量预加载）；tick→bar 聚合也在 qsg 侧做；hlib_rs 核心不改动，仅通过 path 依赖引用其 `signal` + `market_data_types` crate。
>
> **开工前需补侦察的 fact**（executor 在对应 task 前自行查）：
> - qsg-aggregation 如何 path 依赖 hlib_rs 的 `signal`/`market_data_types` crate（hlib_rs 是否可被外部 workspace path 引用，还是需复制类型定义）。
> - MDBX `StepData.type` 枚举语义 → Entrust/Transaction 的映射规则（Task 4.1）。
> - hlib `BarType` 枚举值（分钟/秒/日等，tick→bar 聚合时选择）。

### Task 1.1: quote-ingest 骨架 + MDBX 只读接入

**Files:**
- Create: `qsg-aggregation/crates/quote-ingest/Cargo.toml`
- Create: `qsg-aggregation/crates/quote-ingest/src/lib.rs`
- Create: `qsg-aggregation/crates/quote-ingest/src/mdbx_reader.rs`
- Test: `qsg-aggregation/crates/quote-ingest/tests/mdbx_reader.rs`

**Interfaces:**
- Consumes: `quotedb` crate（path 依赖 `../../../../live-quote/rust-src` 或复制源码入 qsg-aggregation，由 executor 侦察后定）
- Produces: `MdbxReader::read_range(cat, from, n) -> Vec<(u64, Vec<u8>)>` 的薄封装 + `TickDecoder`（260B → 结构体）

**Steps**（概要，开工时按 TDD 细化）:
- [ ] 写失败测试：打开测试 MDBX 库读 tick 计数
- [ ] 实现 mdbx_reader 薄封装
- [ ] 通过测试 + 提交

### Task 1.2: tick → hlib Tick 类型转换

**Files:**
- Create: `crates/quote-ingest/src/convert.rs`
- Test: `crates/quote-ingest/tests/convert_tick.rs`

**Interfaces:**
- Produces: `fn tick_to_hlib(raw: &StockTickData) -> market_data_types::Tick`

**Steps**:
- [ ] 侦察 hlib `Tick` 完整字段（`market_data_types/src/tick.rs`），列出 MDBX `StockTickData` → `Tick` 的字段映射
- [ ] 写失败测试：一条已知 tick 字节 → 期望 hlib Tick
- [ ] 实现转换
- [ ] 通过 + 提交

### Task 1.3: qsg 侧流式 Signal 驱动循环 + tick→bar 聚合

**Files:**
- Create: `crates/quote-ingest/src/engine.rs`（流式事件循环）
- Create: `crates/quote-ingest/src/bar_aggregator.rs`（分钟 K线聚合）
- Test: `crates/quote-ingest/tests/engine.rs`
- Test: `crates/quote-ingest/tests/bar_aggregator.rs`

**Interfaces:**
- Consumes: `Signal` trait + `SignalFactory`（hlib `signal` crate）、`SignalContext`、`Tick`/`BarData`（`market_data_types`）
- Produces:
  - `StreamingEngine::new(factory: Box<dyn SignalFactory>) -> Self`
  - `StreamingEngine::on_tick(&mut self, tick: Tick) -> Vec<SignalData>`（逐条分发，返回本次 emit 的信号）
  - `BarAggregator::on_tick(&mut self, tick: &Tick) -> Option<BarData>`（分钟窗口切换时返回上一根完成的 bar）

**Steps**（开工时按 TDD 细化，参考 hlib `FactorEngine.process_symbol_collect` 的事件分发逻辑）:
- [ ] 写失败测试：BarAggregator 喂跨分钟 tick，断言窗口切换时 emit 上一根 bar（start_ts/end_ts/open/high/low/close/volume 正确）
- [ ] 实现 bar_aggregator（窗口状态：当前分钟 OHLCV，跨分钟时 emit 上一根 + 归零）
- [ ] 写失败测试：StreamingEngine 逐条喂 tick，断言 signal 收到 on_tick 且通过 ctx.emit 输出 SignalData
- [ ] 实现 engine（逐条分发，on_start → on_tick/on_bar → 返回 emit 的 SignalData，不做全量排序）
- [ ] 通过 + 提交

### Task 1.4: 共享内存序列化（连续追加，替代单槽 seqlock）

**Files:**
- Create: `crates/shared-mem-core/src/seq.rs`（新增序列存储，不改旧 shm.rs）
- Test: `crates/shared-mem-core/tests/seq.rs`

**Interfaces:**
- Consumes: SignalData（hlib）
- Produces: `SeqWriter::append(&SignalData) -> send_seq`、`SeqReader::read_from(send_seq) -> Vec<SignalData>`（下游游标增量读）

**Steps**:
- [ ] 设计内存布局（每帧：send_seq + payload_len + payload，环形或按日段追加，容量上限由 Phase 2 背压测试定）
- [ ] 写失败测试：写 3 帧 → 从游标 1 读回 3 帧
- [ ] 实现
- [ ] 通过 + 提交

### Task 1.5: quote-ingest 主程序串通 MDBX→hlib→共享内存（含重启恢复）

**Files:**
- Create: `crates/quote-ingest/src/main.rs`

**Interfaces:**
- Consumes: Task 1.1–1.4 全部
- Produces: 可执行 `quote-ingest <db_dir> [--start N] [--replay]`，串通全链路；
  `--start N` 即重启恢复入口：从 RecvIdx=N 快速重放喂 hlib 重建内部状态（首封时间/K线窗口），
  追到最新后转实时跟随（对应 Spec「重启恢复：从 MDBX 重放重建状态」）。

**Steps**:
- [ ] 端到端测试：回放一小段 MDBX，断言共享内存出现信号
- [ ] 端到端测试：`--start 大值` 验证断点续传（不从头重放）
- [ ] 实现 main
- [ ] 通过 + 提交

---

## Phase 2：背压/吞吐测试

### Task 2.1: 回放吞吐基准测试

**Files:**
- Create: `crates/quote-ingest/benches/throughput.rs`

**Steps**:
- [ ] 用 MDBX 实际数据测 hlib 全速回放吞吐（信号/秒）
- [ ] 测下游（模拟 python）消费吞吐
- [ ] 记录结论，决定共享内存背压策略（背压信号 vs 环形覆盖）

---

## Phase 3：python backend 改造（Qsg_Monitor 仓库）

### Task 3.1: 共享内存 reader（Python 侧）

**Files:**
- Create: `service/app/persistence/shm_reader.py`
- Test: `service/tests/test_shm_reader.py`

**Interfaces:**
- Consumes: Phase 1.4 的共享内存布局
- Produces: `read_signals(send_seq) -> list[SignalData]` + 游标持久化到 SQLite

### Task 3.2: 退出逐条 tick 消费

**Files:**
- Modify: `service/app/main.py`（`_consume_tick` 改造为从共享内存读信号，不再逐条处理 tick）
- Modify: `service/app/quote/control.py`（live/replay 模式改为触发 quote-ingest，而非本地消费）

**Steps**:
- [ ] 写失败测试：live 模式下不启动本地 tick 消费，改读共享内存
- [ ] 实现
- [ ] 通过 + 提交

---

## Phase 4：order 转换 + 封板/连板/K线 signal 落地（需 hlib_rs 联调）

### Task 4.1: order(StepData) → Entrust/Transaction 转换

**Files:**
- Create: `crates/quote-ingest/src/order_convert.rs`

**Interfaces:**
- Produces: `fn stepdata_to_hlib(raw: &StepData) -> OrderEvent`（Entrust 或 Transaction）

**Steps**:
- [ ] 侦察 MDBX StepData.type 枚举语义 + hlib Entrust/Transaction 字段
- [ ] 写映射表 + 失败测试
- [ ] 实现 + 通过 + 提交

### Task 4.2: 封板/连板/一字板/竞价涨停 signal（hlib 仓库，单独立项）

> 本 task 在 hlib_rs 仓库执行，需单独在 hlib_rs 立项联调，不在本计划内展开。

### Task 4.3: K线聚合 signal（复用 hlib 现有 bar 算法）

**Steps**:
- [ ] 侦察 hlib 现有 K线/BarCloseSignal 案例，复用或参考实现分钟 K线 signal
- [ ] 输出已完成 bar → 落 SQLite kline_bar 表（qsg-aggregation 保存）

---

## 附录 A：Shared Understanding 决策记录（Spec）

数据流：`quote_server → MDBX → qsg-aggregation quote-ingest(read_range) → hlib Signal(增量算法+事件判定) → 共享内存(连续追加,按交易日) → python backend(游标增量读) → API/前端`

| 决策 | 结论 |
|------|------|
| 迁移范围 | 全部处理逻辑（封板/连板/K线/竞价涨停/报警） |
| 归类 | 有状态 = hlib Signal 内部中间变量 + 增量算法 |
| 部署 | qsg-aggregation 新增 quote-ingest crate |
| hlib 数据源 | 从共享内存读，不直接连 MDBX |
| 存储模型 | 连续追加（非环形），按交易日，只存日内 |
| 事件判定 | hlib 判定，qsg-aggregation 保存 |
| 回放一致性 | 调度器只改节奏，数据序列逐条一致 |
| signal-code-spec | 放弃，统一 hlib Signal trait |
| 持久化 | 游标/状态先 SQLite，后续 RDS |
| 重启恢复 | 从 MDBX 该日 RecvIdx=1 重放重建 hlib 状态 |
| 关键风险 | 共享内存背压（Phase 2 测试后定策略） |

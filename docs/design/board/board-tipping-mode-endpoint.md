# 翘板模式04 取数：grill 决策记录

> **本文是什么**：「翘板模式04」的 grill 决策记录（含一次**重新定义**）。
> **定成什么**：权威契约见 `docs/design/board/board-contract.md` §6.10；代码见
> `service/app/board/tipping_mode.py`。

---

## 1. 背景与重新定义

旧契约（`board-contract.md` §3）把 `tipping_mode` 定义为「今日曾触板（涨停）且当前未封板」。
**2026-09 重新定义**为「**今日曾跌停 ∧ 已撬开**」——即**跌停板被撬开**（跌停撬板）。
旧口径作废。

- **判据**：今日曾跌停（`low <= lower_limit`）∧ 已撬开（最新价 > 跌停价）。
- 与「涨停」无关；与首板/连板的池判据也无关（不再看 `prev_limit_times`）。

## 2. 决策树（每个决定 + 理由）

| # | 决定点 | 结论 | 理由 |
|---|---|---|---|
| 1 | 定义 | 今日曾跌停 ∧ 已撬开 | 用户明确"今天跌停，然后最新价和跌停价对比" |
| 2 | 数据源 | **Python tick 流**（不是 shm） | shm 快照槽**没有 `lower_limit`/`low`**（Rust `update_tick` 不写），只有 `QuoteTick`/`StockSnapshot` 有 |
| 3 | 挂载点 | **`main.py::_consume_tick`（逐 tick）** | 逐 tick 能拿整条 `QuoteTick`（含 `acc_turover`），`#9 金额`才有真源 |
| 4 | 视图 | **实时视图**：满足才有行，不满足即 DELETE | 用户确认 |
| 5 | `#1 时间` | 实时 tick 时间（`tick.time`） | 与其他表一致 |
| 6 | 冻结列 | **无** | 与盘中类表一致 |
| 7 | `#12/#13` | 预留列，恒 `null` | 用户确认 |
| 8 | 合并路由 | 并进现有 `GET /board/first-board-auction`（落在**容量组**） | 前端零改 |
| 9 | 跨仓 | **不做**（不改 Rust 往 shm 补 `lower_limit`/`low`） | 走 Python tick 流即可，零跨仓 |

## 3. 关键辨析：为什么必须绕开 shm

shm 快照槽是固定布局，`snapshot_store.rs::update_tick()` 只写到 `ask_v2(162)`，
`update_seal()` 再写封板字段；**从头到尾没有 `lower_limit`（跌停价）、没有 `low`（最低价）**。
Python `snapshot_reader.read_snapshots()` 读的也是这套布局。而「翘板」只需要这两个字段。

进程内却有：`main.py::_consume_tick` 逐 tick 更新 `market_state.tick_cache`，其 `StockSnapshot` 含

```python
snap.low         = tick.low if snap.low == 0 else min(snap.low, tick.low)  # 全天累计最低价
snap.lower_limit = tick.lower_limit                                        # 跌停价
```

**两条路对比**：
- (a) 用 Python tick 流 —— 零跨仓、数据现成；表/合并/前端不变，只是数据源从 shm 换成进程内 tick。**已采用**。
- (b) 改 Rust 把 `lower_limit`/`low` 写进 shm —— 跨仓、需两侧 ABI 同批（同 P2 的发布代价）。**否决**。

**附带收益**：本表 `#9 金额` 取 `tick.acc_turover`，是**真值**——不像其余四张表读 shm 的 `amount(170)`（P2 → 恒 `0.0`）。

## 4. 实现落点

| 层 | 文件 |
|---|---|
| 表结构 | `service/app/persistence/schema.py`（新增 `tipping_mode_snapshot`） |
| 写入端 | `service/app/board/tipping_mode.py::update_tick`（挂 `main.py::_consume_tick`） |
| 读取端 | `service/app/board/tipping_mode.py::build_rows / build_panels` |
| 合并 | `service/app/board/router.py`（`_merge_panels` 的 payloads 增加该 builder） |
| 测试 | `service/tests/test_tipping_mode.py` |

**实现细节**：写入端用模块级 `_active: set[str]` 记录当日已入表的 ts_code（免逐 tick SELECT）；
`trade_date` 变化（换日/换回放）时清空。价格比较带 `1e-6` 容差（f32→f64 尾差）。

## 5. 部署前提
- **P1 硬前提**：`service` 与 `quote-ingest` 必须同用户，否则 shm 读不到——但**本表不读 shm**，
  它依赖 `QuoteControl` 是否在逐 tick 消费（当前 `lifespan` 里 `QuoteControl` 与 `signal_ingest` 都启动）。
- 须在盘中运行，否则当天补不回来。

# 数据处理迁移方案：Python → Rust（hlib_rs / qsg-aggregation）

**日期**: 2026-09-14  
**触发**: 回放大数据量时 Python 服务卡顿，无法稳定服务  
**决策**: 将 tick/index/order/signal 数据处理从 Python backend 迁移到 Rust 侧  
**状态**: 方案待确认（重大架构决策，未开始实施）

---

## 一、现状与问题

### 当前 Python backend 承担的数据处理（`_consume_tick`）
```
tick 到达 → _consume_tick
  ├─ quote_engine.evaluate(tick)     # 三条件报警（涨幅/开盘封板/连板）
  ├─ tick_cache.update(tick)         # 快照缓存（封板状态/首封/一字板）
  ├─ update_auction_limit(tick)      # 集合竞价涨停
  ├─ sector_engine.process(tick)     # 题材引擎（连板/首封/炸板/热度）
  └─ async_bar_aggregator.update     # K线聚合
```

### 问题
1. **回放卡顿**：全速回放 8283 万条 tick，逐条 `_consume` 是同步 CPU 密集操作，
   阻塞 asyncio 事件循环，导致 API 请求饿死（实测 switch 到 replay 后 curl 20s 超时）。
2. **状态在内存**：连板/首封/炸板/一字板/K线等状态只存内存，重启丢失，无法排查。
3. **Python 性能瓶颈**：单线程事件循环 + GIL，无法利用多核，大数据量吞吐受限。

### 现有 Rust 侧能力（已具备基础）
- **hlib_rs**：Rust 信号计算库，已处理 tick（含 bid/ask 10档），有 index_composer 等。
- **qsg-aggregation**：Rust 聚合层骨架（shared-mem-core / signal-runtime / strategy-runtime / scheduler），
  约 1784 行，M2/M3 骨架已就位，共享内存中转 + 调度器雏形。
- **quotedb**（live-quote/rust-src）：MDBX 只读库，`read_range`/`count`/decode 已可用。

---

## 二、目标架构

```
[数据源]
  quote_server → MDBX（tick/order/index 落地，含 bid/ask）
  tushare_db   → 静态数据（stock_basic / limit_list / 新闻）

[Rust 侧：hlib_rs + qsg-aggregation]  ← 数据处理迁移到这里
  ├─ 从 MDBX 增量读 tick/order/index
  ├─ 封板推算 / 连板 / 首封 / 炸板 / 一字板 / 竞价涨停
  ├─ K线聚合（bar）
  ├─ signal 计算（hlib_rs 已有）
  ├─ 不可变状态 → 落库（RDS）
  └─ 结果 → 共享内存 / 信号输出端点

[Python 侧：Qsg_Monitor service]  ← 只做 API + 前端
  ├─ 从输出端点 / RDS 读结果
  ├─ 订阅过滤 + SSE 推送
  └─ 不再逐条处理 tick
```

---

## 三、不可变状态清单（生成后不改动，必须落库）

> 核心原则：**一旦生成就不再变动的状态，必须持久化到数据库**，用于排查、断点续传、
> 服务重启恢复、以及迁移到 Rust 后与 Python 侧对账。

### 分类 A：盘前静态数据（当日不变，来自 tushare/新闻）

| 状态 | 来源 | 当前存放 | 建议表 |
|------|------|---------|--------|
| 股票名称/行业 | tushare stock_basic | `market_state.stock_names` | `stock_basic` |
| 昨日涨停/跌停 | tushare limit_list_d | `market_state.prev_limit_up/down` | `daily_limit` |
| 新闻 | 新闻源 | sector 模块 | `news` |
| 题材定义 + 成分 | tushare 题材 | TopicWindow | `topic` / `topic_component` |
| 连板天数（昨日） | limit_list + 历史 | hist_cache | `consecutive_board` |

### 分类 B：盘中首次生成后固定的状态

| 状态 | 生成时机 | 当前存放 | 建议表 |
|------|---------|---------|--------|
| 首次涨停价 | 首条含 upper_limit 的 tick | `_ul_cache` | `kline`/`seal_event` |
| 首次开盘价 | 首条 open>0 的 tick | `_open_cache` | `kline`/`seal_event` |
| 竞价涨停 | 09:15-09:25 | `auction_limit_up` | `auction_limit` |
| 一字板 | 开盘判定 | `is_one_word` | `seal_event` |
| 首次触板时间 | 首次 high>=涨停价 | `first_touch_time` | `seal_event` |
| 首次封板时间 | 首次封住 | `first_seal_time` | `seal_event` |
| 已生成 K线 | 每根 bar 收盘 | bar 存储 | `kline_bar` |

> 说明：`seal_state`（首封/回封/炸板N次）是**持续演变**的状态（炸板会改回封），
> 但每个事件（首封时刻、每次炸板、每次回封）本身是**不可变事件**，应追加记录而非覆盖。

---

## 四、数据库设计（RDS：MySQL 或 PostgreSQL）

按 `trade_date` 分区/索引，所有表带 `trade_date` 便于排查某日数据。

### 表清单

```sql
-- 股票基础信息（盘前加载）
stock_basic(ts_code PK, name, industry, list_status, updated_at)

-- 涨跌停（盘前加载，按 trade_date）
daily_limit(trade_date, ts_code, limit_type U/D, limit_times, close, name, PK(trade_date,ts_code))

-- 新闻（盘前加载）
news(id, trade_date, ts_code, title, source, published_at)

-- 题材 + 成分（盘前加载）
topic(topic_id PK, topic_name, trade_date)
topic_component(trade_date, topic_id, ts_code, PK(trade_date,topic_id,ts_code))

-- 连板（盘前计算）
consecutive_board(trade_date, ts_code, limit_times, stage, PK(trade_date,ts_code))

-- 竞价涨停（09:25 固定）
auction_limit(trade_date, ts_code, bid_p, bid_v, upper_limit, time, PK(trade_date,ts_code))

-- 封板事件（不可变事件追加，不覆盖）
seal_event(
  id PK AUTO_INCREMENT,
  trade_date, ts_code,
  first_touch_time, first_seal_time,
  is_one_word, is_touched, is_sealed,
  seal_amount,           -- 封单金额
  event_type,            -- first_seal / zhaban / reseal
  event_time,            -- 事件发生时刻
  INDEX(trade_date, ts_code)
)

-- K线（每根 bar 收盘后追加，不可变）
kline_bar(trade_date, ts_code, timeframe, bar_time, open, high, low, close, volume, amount,
          PK(trade_date,ts_code,timeframe,bar_time))
```

### 迁移路径
- 短期：SQLite（现有 `/nas/qsg_monitor/state/`），表结构先行
- 长期：切换到阿里云 RDS（用户已部署），仅改连接串

---

## 五、分阶段迁移计划

### 阶段 0（立即，本周）：不可变状态落库（Python 侧先做，不迁移）
- 按上面表结构，在 Python 侧把不可变状态写入数据库（盘前数据 + 盘中事件）
- 目的：先解决"无法排查"，为后续 Rust 迁移提供对账基准
- **不阻塞**：纯增量，不动现有内存逻辑

### 阶段 1（下周）：tick 消费迁移到 Rust
- 在 qsg-aggregation 新增 `quote-ingest` crate：
  - 复用 quotedb 从 MDBX 增量读 tick/order/index
  - 实现封板推算 / 连板 / 首封 / 炸板 / 一字板 / 竞价涨停（逻辑平移自 snapshot.py + realtime.py）
  - 不可变状态 → RDS
  - 结果 → 共享内存（shared-mem-core）
- Python 侧 `_consume_tick` 退化为「从共享内存/输出端点读快照」

### 阶段 2：K线聚合迁移
- bar 聚合逻辑（async_bar_cache）迁到 Rust，落 RDS `kline_bar`

### 阶段 3：signal 计算迁移
- 复用 hlib_rs 的 signal 计算 + qsg-aggregation 的 signal-runtime
- 三条件报警（pct_change_8/open_board/consecutive_board）按 signal-code-spec 实现为预置信号

### 阶段 4：题材引擎迁移 + 前端对接
- 题材热度/成分迁移，前端从 Rust 输出端点读

---

## 六、与契约/边界的关系

- **signal-code-spec**：信号/策略三段式契约已就位，阶段 3 直接复用，不新造契约。
- **聚合层边界**（CONTEXT.md）：聚合层只做信号读写中转，不做策略组合；
  封板推算/K线聚合属于"数据处理"，放在 qsg-aggregation 的 quote-ingest（独立进程），
  不阻塞聚合层共享内存读写。
- **回放一致性**：Rust 侧从 MDBX 读（实时/回放同源），与已完成的 `quote_live` 方案一致。

---

## 七、立即行动项

1. ⬜ 记录 RDS issue（用户已部署阿里云 RDS，SQLite → RDS 迁移，不急）
2. ⬜ 记录「数据处理迁移 Rust」issue
3. ⬜ 记录「回放 switch 挂起」bug（Python 事件循环被全速回放阻塞，属本次迁移要解决的根因）
4. ⬜ 阶段 0：设计不可变状态落库的 SQLite 表结构并落地

---

## 八、风险与依赖

| 风险 | 说明 | 应对 |
|------|------|------|
| 迁移周期长 | 阶段 1-4 需数周 | 分阶段，每阶段独立可验证 |
| Python/Rust 对账 | 迁移需保证结果一致 | 阶段 0 先落库，作为对账基准 |
| 契约变更 | 不能单方改 signal-code-spec | 严格遵守三段式契约 |
| RDS 网络延迟 | 高频事件写入 RDS 有延迟 | 事件批量写，K线按 bar 收盘写 |

---

**本方案为重大架构决策，待确认后按阶段实施。当前先做阶段 0（不可变状态落库），不动现有内存逻辑。**

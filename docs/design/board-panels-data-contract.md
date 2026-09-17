# 看板（/board/panels）取数契约

> 适用范围：策略分组监控看板 6 张策略表的数据来源与产出方。
> 术语见 `CONTEXT.md`；字段底座见 `docs/domain/data-sources.md`；架构见 `docs/plan_20260907.md`。
> 代码单一事实来源：`service/app/board/columns.py`（列契约）、`service/app/board/sources.py`（取数）、
> `service/app/board/groups.py`（表归属）。本文档与这三处必须一致——`service/tests/test_board_columns.py`
> 会逐列比对 §2/§3（字段、展示名、按表差异标记），任一侧改动未同步另一侧即测试失败。

## 1. 为什么重写（旧实现的缺陷）

`/board/panels` 原实现（`board/selectors.py` + `board/scoring.py`）是临时拼装：

1. **取数入口错**：`load_candidates_for_date()` 把 `/market/stocks`（"昨日涨停 ∪ 今日触板 ∪ 竞价涨停"
   的关注池）当候选池，历史日期则读快照文件（`/nas/qsg_monitor/snapshots/*.json`）；
   两种池子的语义都与"6 张策略表"无关。
2. **编造数值列**：`normalize_candidate()` 在字段缺失时用公式兜底算 `score`、`seal_prob`
   （`score = clamp(pct*5 + 封板加成 25, 0, 100)`、`seal_prob = clamp(pct*4 + 35, 0, 99)`），
   看板上显示的得分/封板概率是假数据。
3. **列与来源无对应**：`float_mv`、`amount` 在候选池里根本不存在，恒为 `None`；
   `auction_pct` 缺省回落到 `pct_chg`，竞价涨幅显示的是实时涨幅。
4. **表归属靠猜**：`scoring.build_strategy_tables()` 用 `auction_pct >= 3` 判竞价、用 `_limit_times`
   （实为"昨日板数"）判首板/连板、用 `float_mv >= 5e8 或 amount >= 1e8` 判容量——
   但这两个字段都取不到，容量表实际是空表。

## 2. 列口径：代码/名称

看板列面共 **13 列**（"代码/名称"在需求里算一项，实际渲染为两列）：

时间、概念、异动原因、代码、名称、涨幅、得分、封板概率、金额、流值、最新价、竞价涨幅、竞价金额。

## 3. 13 列逐列来源与产出方

单位约定：金额/流值/竞价金额均为**元**（前端 `amount()` 以 1e8 显示"亿"）；
得分为 0-100 分制；封板概率为百分比数值；时间为 `HH:MM:SS`。

| # | 列 | 字段 | 产出方（owner） | 载体 / 读取路径 | 更新时机 | 缺失行为 | 按表差异 |
|---|---|---|---|---|---|---|---|
| 1 | 时间 | `time` | 聚合层 `seal-signal` 封板状态机（首触/首封边沿 emit） | `immutable.db.stock_status.first_seal_time` / `first_touch_time`；竞价表用 `auction_limit.time` | 状态机 emit 事件信号时（**不是每 tick**；触板未封板标的不落库首触时间，见 §4 缺口） | `null` | **按表**：`time_source=auction` 的两张竞价表取 `auction_limit.time`；`time_source=seal` 的其余 4 表取 `first_seal_time` → `first_touch_time` |
| 2 | 概念 | `topics` | 题材引擎 `SectorEngine.topic_window`（`kpl_concept_cons` 盘前构建） | 内存 `topic_window` 题材名（候选取前 5）→ 按 hot_num 取前 3 | 盘前构建 + 盘中 tick 标 active | 降级 `events.db.layer`；仍无 → `[]` | 6 表相同 |
| 3 | 异动原因 | `reason` | 外部事件库 `event-stocks-3d` | `events.db.reason`（`main_id = primary_main_id` 或 `main_id IS NULL`，按 `calendar_day` 降序取最新） | 事件库每日/每小时更新 | `null` | 6 表相同 |
| 4 | 代码 | `code` | 各来源主键派生（ts_code → 6 位） | 各来源 `ts_code` | — | 无代码则整行丢弃 | 6 表相同 |
| 5 | 名称 | `name` | Tushare `stock_basic`（盘前落库） | `immutable.db.stock_basic.name` | 盘前加载 | 降级 `market_state.stock_names` → `daily_limit.name`；仍无 → 6 位代码 | 6 表相同 |
| 6 | 涨幅 | `pct_chg` | 聚合层（shm 快照实时值 / `seal-signal` 事件时点值） | shm 快照 `pct_chg`（仅当日、每 tick）；无快照或无可用价时回落 `immutable.db.stock_status.pct_chg` | 每 tick（快照）/ 状态机 emit（事件时点值） | 竞价表降级用同源的 `auction_pct`；否则 `null` | **按表**：仅 `time_source=auction` 的两张竞价表降级用 `auction_pct`；`time_source=seal` 的 4 张盘中表保持 `null`（不编造） |
| 7 | 得分 | `score` | **策略计算任务**（`strategy-runtime` 的 `StrategyCode`） | 策略输出端点 → `immutable.db.strategy_score.score` | 每次策略计算任务运行 | `null`（**不编造**） | **按表**：按 `strategy_id = 表 id` 精确匹配，6 张表取 6 个不同策略的打分 |
| 8 | 封板概率 | `seal_prob` | **策略计算任务**（输入含聚合层封板状态信号） | `immutable.db.strategy_score.seal_prob` | 同上 | `null`（**不编造**） | **按表**：同 `score` 行（同一 `strategy_id`） |
| 9 | 金额 | `amount` | 行情 tick `acc_turover`（累计成交额） | 聚合层 `MarketSnapshotStore` 快照槽 `amount` → `snapshot_reader` | 每 tick（仅当日有快照） | `null`（历史日期无快照） | 6 表相同 |
| 10 | 流值 | `float_mv` | Tushare `daily_basic.circ_mv`（本地日频库，单位万元） | `HistCache.data[*].float_mv`（万元）→ 边界换算为元 | 盘前加载（回放按回放日重建） | `null` | 6 表相同 |
| 11 | 最新价 | `price` | 聚合层（shm 快照实时值 / `seal-signal` 事件时点值） | shm 快照 `price`（仅当日、每 tick）；无快照或无可用价时回落 `immutable.db.stock_status.price` | 每 tick（快照）/ 状态机 emit（事件时点值） | 非正价格按缺失处理 → `null` | 6 表相同 |
| 12 | 竞价涨幅 | `auction_pct` | 09:25 竞价快照 | `immutable.db.auction_limit.pct_chg` =（09:25 撮合价 − 昨收）/ 昨收 | 09:25 落库一次 | `null` | 6 表相同 |
| 13 | 竞价金额 | `auction_amount` | 09:25 竞价快照（tick `acc_turover` @09:25） | `immutable.db.auction_limit.amount`（元） | 09:25 落库一次 | `null` | 6 表相同 |

**盘中值（涨幅 / 最新价 / 封单金额）的来源优先级**：**按来源整体切换**，不逐字段拼两个口径——

1. `shm 快照`（聚合层 `MarketSnapshotStore`）：仅 `?date=` 为当日时启用、每 tick 更新，**实时值的权威源**；
2. `immutable.db.stock_status`：`seal-signal` 在封板状态边沿（首封/炸板/回封）emit 时写入的
   **事件时点值**，既是历史日期的唯一来源，也是快照不可用（尚无 tick、`price <= 0`）时的降级源。

即 live 读快照、历史读 `stock_status`，同一行不会出现"价格来自快照、涨幅来自事件时点"的混口径。
快照优先的根因是 `stock_status` **不随每 tick 更新**（聚合层只在状态边沿 emit）。

**竞价价的两个口径**：`auction_limit.bid_p` 存 09:25 的买一价（`bid_p1`），用于判定"竞价价 ≥ 涨停价"
（竞价表入池口径）；`auction_limit.pct_chg` 用 09:25 撮合价（`tick.price`，缺失回落 `bid_p1`）算涨幅。
两者是同一时刻的两个字段，分别服务"入池判定"与"展示涨幅"，不得互相替代。

「按表差异」列：标 **按表** 的列，取值随所属策略表变化；标 `6 表相同` 的列取自同一份 `BoardFacts`，
同一标的出现在多张表时取值必然一致。分派点在 `service/app/board/groups.py` 的 `build_row` /
`_row_time` 与 `StrategyTableSpec.time_source`。

### 3.1 0 与 null 语义

- **0 是合法值**：平盘涨幅（`pct_chg = 0`）、开盘前尚无成交（`amount = 0`）都要照原样展示
  （前端 `0.00%` / `0`），不得当成"没数据"。
- **缺失必须是 null**：来源没有该字段时，落库端写 NULL、读取端返回 `None`、前端显示 `-`。
  **任何一端都不得用 `0.0` 兜底**——`persist_signals` 曾用 `vals.get(key, 0.0)`，
  那会把"没取到"变成"涨幅 0.00%"，属于同一类编造。
- **唯一例外**：`最新价 <= 0` 视为不可用（0 不是合法成交价），按缺失处理；该行没有可用价时
  涨幅一并置空——两者来源同一处，不能只留一个。
- 竞价表在盘中值到达前，涨幅可用**同源**竞价涨幅降级（§3 #6），这是唯一允许的"用另一列顶替"的情形。

### 3.2 响应信封与非列字段

13 列之外，下列字段同样是前端契约的一部分：

| 字段 | 产出方 | 语义 |
|---|---|---|
| `date` | 请求参数（缺省见 §4「默认交易日」） | 本次查询的**交易日**，回显实际使用的值 |
| `market_time` | 本次全部事实里最大的时间（首封/首触/竞价） | 页面"市场时间"；无数据为空串 |
| `session` | 由 `market_time` 推导 | 集合竞价 / 盘中 / 午间休市 / 收盘 / 无数据。**不得用墙钟**，否则查历史日期时显示的是今天所处时段 |
| `groups[].metrics.open_pct` / `high_pct` / `low_pct` / `close_pct` | `board.panels._metrics`（取数源：`stock_status` 的 `open`/`high`/`low`/`price` + `pre_close`） | 组内**可见标的等权平均**的四价相对昨收涨跌幅（%）：开 = mean((open − pre_close)/pre_close)、高 = mean((high − pre_close)/pre_close)、低 = mean((low − pre_close)/pre_close)、收 = mean((price − pre_close)/pre_close)，保留 2 位小数。"收"与行内「涨幅」列同一个价（live 快照优先、回落 `stock_status`）。逐项独立取有效样本（`pre_close > 0` 且该项价格 `> 0`），某项无有效样本返回 `null`（前端 `-`），**不得**用其它列推算 |
| `groups[].metrics.emotion`、`position` | **无口径（恒 null）** | 组级指标暂无业务定义；旧实现用组内平均涨幅冒充"高开低收"，已移除。待业务给定口径与产出方后补齐 |
| `groups[].metrics.status` | 固定 `监控中` | 展示态 |
| `tables[].seal_rate` | `groups.build_tables` | 封板率 = 已封板标的 / 可见标的；可见标的为 0 时返回 `null`（前端 `-`） |
| `tables[].count` | 同上 | 可见标的数 |
| `rows[].row_id` | 各来源 ts_code | 行主键（前端选中 / K线抽屉） |
| `rows[].hidden` | **无产出方（恒 false）** | 前端"隐藏记录"开关据此过滤；当前没有来源产出该标记，开关筛不掉任何行 |
| `rows[].news` | `events.db.title`（缺失回落 `topic_name`） | 资讯组"新闻事件"列（替代"异动原因"） |

**组级「高开低收」的两条已知局限**（来自取数源 `stock_status` 的写入时机，不是实现缺陷）：

1. `stock_status` 只在封板状态边沿（首封/炸板/回封）emit 时更新，所以 `high`/`low` 是**事件时点值**，
   不是当日最终最高/最低价；`open` 是当日开盘价（首个 tick 后固定），不受影响。
2. 从未封板的标的（只触板）没有 `stock_status` 行，会被整组统计跳过——早盘竞价阶段（09:25~首封前）
   该组可能尚无有效样本，四项显示 `-`，这是"不兜底"的预期表现。

**刷新语义**：§3 的"每 tick"指**数据源侧**写入频率；端到端当前是**按需拉取**
（前端打开页面或切换日期时请求一次，无轮询、无 SSE 推送），看板是"取数时刻的快照视图"。
实时刷新通道见 §8。

## 4. 6 张策略表的归属口径

6 张表是 **6 个策略的标的池**，最终归属由"策略计算任务"产出（`strategy_id` 与表 id 同名），
看板只做读取中转。策略库落地（M9）之前，`board/groups.py` 用下表规则作为**明确替身**，
规则集中在一处、可测试、且不产出任何数值列。

| 表 id | 表名 | 分组 | 池规则（替身口径） |
|---|---|---|---|
| `first_board_auction` | 首板竞价01 | 首板组 | 昨日未涨停（`prev_limit_times = 0`）且 09:25 竞价价 ≥ 涨停价 |
| `first_board_intraday` | 首板盘中03 | 首板组 | 昨日未涨停 且 今日曾触板（盘中启动） |
| `consecutive_auction` | 连板竞价05 | 连板组 | 昨日涨停（`prev_limit_times ≥ 1`）且 09:25 竞价价 ≥ 涨停价 |
| `consecutive_intraday` | 连板盘中06 | 连板组 | 昨日涨停 且 今日曾触板 |
| `tipping_mode` | 翘板模式04 | 容量组 | 今日曾触板且当前未封板（炸板/回封失败） |
| `capacity_mode` | 容量模式02 | 容量组 | 流通市值 ≥ `BOARD_CAPACITY_FLOAT_MV`（默认 50 亿）或 成交额 ≥ `BOARD_CAPACITY_AMOUNT`（默认 5 亿） |

**关注集合**（上述规则的输入范围，`board/sources.collect` 产出）＝
昨日涨停 ∪ 09:25 竞价快照 ∪ 封板状态（`stock_status`）∪ 有策略打分的标的 ∪
全市场快照中已触板/已封板的标的。容量模式与翘板模式也在此集合内筛选——
即「容量达标 ∩ 当日有异动」，与业务确认前不放全市场大市值股进表。

**已知覆盖缺口（触板未封板）**：`stock_status` 只包含**产生过封板/炸板/回封事件**的标的
（聚合层 `SealSignal` 只在状态边沿 emit），`first_touch_time` 也只在事件里带出。因此
"曾触板但从未封板"的标的：`is_touched` 仍成立（由快照价 ≥ 涨停价推出），但**时间列为 null**
——`翘板模式04`（触板 ∧ 未封板）几乎整表如此；历史日期连快照都没有，这类标的可能整只取不到。
修复方案见 §8「首触时间」。

**待业务确认**：`翘板模式04`（炸板回落 vs 跌停撬板）与 `容量模式02` 的阈值口径由业务侧给定后
只改 `groups.py` 常量；`容量模式02` 是否要求"有板"同样待确认（当前口径不要求）。

**`daily_limit.trade_date` 语义（写入端）**：键是**该盘前数据所服务的交易日**（即看板 `?date=` 的取值），
不是涨停发生日——09/16 盘前加载的"昨日涨停"按 `trade_date='20260916'` 落库。
写入点有两处：实盘启动（`main.lifespan`，键取 `trade_cal` 的最近交易日）与
回放加载上下文（`market/context.load_for_trade_date`，键取回放日期）。

**默认交易日（读取端）**：`/board/panels` 不带 `?date=` 时取 `sources.latest_trade_date()`——
`immutable.db` 中 `daily_limit` / `auction_limit` / `stock_status` 三表 `MAX(trade_date)` 里
≤ 今日的最大值，库为空时回退日历今日。这样周末/节假日缺省查询仍落在最近一个有数据的交易日上，
不会因为"日历今日"没有 `daily_limit` 而让连板/首板分组整体退化成"一律首板"。

## 5. 改后的取数链路

```
行情 tick（MDBX / live）
  └─ quote-ingest (Rust, qsg-aggregation)
       ├─ SealSignal  ──▶ 共享内存信号序列 ──▶ ShmSignalReader
       │      （只在首封/炸板/回封边沿 emit，不随每 tick emit）
       │                                        ├─ persist_signals ──▶ immutable.db.stock_status / seal_event
       │                                        └─ apply_signals   ──▶ market_state.tick_cache（降级源）
       └─ MarketSnapshotStore（全市场快照槽，含 amount）
                                                  └─ snapshot_reader ──▶ board 盘中列（仅当日）

盘前（Tushare limit_list_d / stock_basic / daily_basic）
  └─ persist_bootstrap ──▶ immutable.db.daily_limit / stock_basic
  └─ HistCache（内存）  ──▶ 流值（circ_mv，万元 → 元）

09:25 竞价
  └─ market/auction.record_auction_snapshot ──▶ immutable.db.auction_limit（价/涨幅/金额）

策略计算任务 (strategy-runtime) ──▶ 策略输出端点 ──▶ persist_strategy ──▶ immutable.db.strategy_score

题材/事件
  ├─ SectorEngine.topic_window ──▶ 概念
  └─ events.db ──▶ 异动原因 / 新闻

/board/panels = sources（逐列取数：缺省交易日 → 关注集合 → 逐列） + groups（表归属） + 组装；
不再自行计算任何数值列。
```

## 6. 本仓库实施内容

**读侧（看板）**

- `service/app/board/columns.py`：13 列契约（唯一事实来源，供测试与本文档对齐）。
- `service/app/board/sources.py`：逐列权威来源读取 + 按来源整体降级（不推算数值）；
  `latest_trade_date()` 提供缺省交易日。
- `service/app/board/groups.py`：6 张表池规则（策略库替身，常量可配）。
- `service/app/board/panels.py`：组装响应（含 `session` 按数据时间推导）；移除 `scoring.py` / `selectors.py`。

**写侧（产出落地，§3 各列因此有值）**

- `service/app/main.py`：注册 `board.router`；实盘启动落 `daily_limit`（键 = 最近交易日）与 `stock_basic`。
- `service/app/persistence/persist_bootstrap.py`：盘前 `daily_limit` / `consecutive_board` / `stock_basic` 落库。
- `service/app/persistence/persist_strategy.py`：策略输出端点记录落库（`strategy_score`）。
- `service/app/market/auction.py`：09:25 竞价快照采集 + 落库（09:30 前落一次）。
- `service/app/market/state.py`：`auction_snapshot` / `prev_limit_up` 内存态（当日降级源）。
- `service/app/market/context.py`：回放加载上下文时落库该日 `daily_limit`。
- `service/app/persistence/persist_signals.py`：封板信号 → `stock_status`；缺失字段写 NULL（§3.1）。
- `service/app/persistence/snapshot_reader.py`：读取快照槽新增的 `amount` / `acc_volume`。
- `service/app/persistence/schema.py`：新增 `strategy_score` 表 + `auction_limit` 增量列迁移。

**前端**

- `frontend/app/board/page.tsx`、`frontend/components/board/*`：6 张表 + 资讯组的渲染与交互。
- `frontend/lib/boardTypes.ts`：`BoardRow` 字段与 13 列契约对齐（测试会比对）。
- `frontend/lib/useBoardPanels.ts`：`GET /board/panels?date=`（按需拉取，见 §3.2 刷新语义）。

**测试**

- `service/tests/test_board_columns.py`：列契约 ↔ 本文档 §2/§3 ↔ 前端 `BoardRow` 三方比对。
- `service/tests/test_board_panels.py`：分组、逐列取值、按表差异、缺省交易日、响应信封。
- `service/tests/test_board_sources.py`：逐列来源与降级（含"来源缺失保持 null"）。
- `service/tests/test_persist_bootstrap.py` / `test_persist_signals.py`：落库回读、0 与 null 语义。
- `service/tests/test_snapshot_layout.py`：共享内存偏移常量快照（跨仓库 ABI，见 §7）。

## 7. 聚合层（qsg-aggregation）实施内容

- `crates/quote-ingest/src/snapshot_store.rs`：快照槽新增 `amount`（f64，累计成交额，元）与
  `acc_volume`（i64，累计成交量，股），偏移 170 / 178，落在 256B 槽内；
  属于"信号读写中转"的原始字段搬运，不做任何计算。`price` / `pct_chg` 仍是**原始 last_price 口径**
  （竞价/非竞价的判断与展示计算在 Python 侧，issue #55）。

**同步发布约束（硬要求）**：Meta 区没有版本字段，槽布局是两侧共享的 ABI——
Rust 改布局与 Python 改偏移必须**同批发布**，否则 Python 会静默读到 0 而不是报错。
`service/tests/test_snapshot_layout.py` 固定了 Python 侧偏移常量，单侧改动会被拦下。

## 8. 尚未落地（需其它里程碑 / 跨仓库）

- **首触时间（跨仓库）**：`seal-signal` 在首触边沿（`is_touched && first_touch_time == 0`）
  额外 emit 一条事件（建议 `event_code = 4.0`，字段同封板事件）；Python 侧 `persist_signals`
  只 UPSERT `stock_status`（写 `first_touch_time`，不改 `is_sealed` / `seal_state`，不追加 `seal_event`）。
  落地后 §4「触板未封板」的时间列与历史日期覆盖缺口一并消除。本仓库无 Rust 工具链，未实施。
- **落库端 0.0 兜底**：`persist_signals` 已改为缺字段写 NULL；但聚合层在 `pre_close <= 0` 时仍会
  下发 `pct_chg = 0.0`（`seal-signal/src/lib.rs`），看板会把"不可计算"显示成平盘——
  需聚合层在昨收不可用时**不下发**该字段（可与上面首触改动同批做）。
- `score` / `seal_prob`：需要 M9 打板领域策略库产出，当前返回 `null`，看板显示 `-`。
- 策略输出端点的网络接入（M4）：`persist_strategy` 已提供落库入口，端到端路由待接。
- `consecutive_board` 表（进板阶段）当前与 `daily_limit` 同源写入，M9 由策略计算任务接管。
- 历史日期若从未经过 §6 的两个落库点（如本次改动之前的日期），`daily_limit` 为空，
  连板/首板分组会退化为"一律按首板"，需要时用 `persist_daily_limit` 回补。
- `rows[].hidden` 没有产出方（策略/人工屏蔽未定），前端"隐藏记录"开关无效。
- 实时刷新（轮询或 SSE）未接：端到端是按需拉取（§3.2）。

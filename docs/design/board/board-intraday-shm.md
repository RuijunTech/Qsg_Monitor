# 看板取数与盘中列共享内存设计（合并文档）

> 本文件已合并并取代原 `docs/design/board-panels-data-contract.md` 与
> `docs/design/auction-snapshot-v2.md`（两份旧文件已删除），是看板 13 列取数契约 +
> 盘中列改走聚合层共享内存（shm）设计的**唯一来源**。
> 术语见 `CONTEXT.md`；架构见 `docs/plan_20260907.md`。
> 代码单一事实来源：`service/app/board/columns.py`（列契约）、`sources.py`（取数）、
> `groups.py`（表归属）、`panels.py`（组装）；`service/tests/test_board_columns.py`
> 会逐列比对本文档 §A2/§A3（字段、展示名、按表差异），任一侧改动未同步即测试失败。
>
> **⚠ 实施范围（2026-09-23 收敛）**：本文档当前**仅实施「首板竞价01」一张表**
> （`strategy_id = first_board_auction`）。其余 5 张策略表与 6 表机制**保留为历史参考**，
> 不再作为本次实施依据；需要恢复时从相应章节取用。范围声明与各节适用性见 **§0**。
> **代码侧尚未收敛**（`groups.py` 仍产出 6 表），文档与代码的差异见 §0.5。

---

# 0. 范围收敛：仅首板竞价01（2026-09-23）

> 本章是**范围声明**，不改写下方 A/B/C 各节原文；各节首部的「范围」标注给出
> 该节在本范围内的适用性。6 表设计整体保留为历史参考。

## 0.1 实施范围

本范围内唯一在做的策略表：

| 项 | 值 |
|---|---|
| 表 id / 策略 id | `first_board_auction`（首板竞价01，首板组） |
| 池判据 | `daily_limit.limit_times == 0`（昨日未涨停）∧ `auction_limit.bid_p >= auction_limit.upper_limit`（09:25 竞价价触及涨停价） |
| `time_source` | `auction` —— 「时间」列取 `auction_limit.time` |
| 涨停价来源 | `auction_limit` **同一行**的 `upper_limit`（见 `groups._auction_at_limit`） |
| 竞价量 | **不判**（只看价，不看 `auction_bid_v`） |

## 0.2 各节适用性

| 节 | 内容 | 本范围内 |
|---|---|---|
| §A2 / §A3 | 13 列列面与逐列口径 | **全量适用**（13 列都要产出，其中竞价/时间 5 列为核心） |
| §A3.1 / §A3.2 | 0 与 null 语义、响应信封 | **全量适用** |
| §A4 | 6 张策略表池规则 | **仅第一行 `first_board_auction` 适用**，其余 5 行历史参考 |
| §A5 | 取数链路 | **收窄**：见 §0.3 最小依赖清单 |
| §A6 | 本仓库实施内容 | **收窄**：按 §0.3 裁剪后再执行 |
| §A7 | 聚合层实施内容 | **条件适用**：仅 §0.4 选② 时需要 |
| §A8 | 尚未落地 | 「首触时间跨仓库 emit」与本范围**无关**；其余按 §0.3 判断 |
| §B | 竞价列来源决策（方案 A） | **全量适用**，且升为首板竞价表的唯一权威源 |
| §C | 盘中列走共享内存 | **条件适用**：仅 `price / pct_chg / amount` 三列；是否实施取决于 §0.4 |

## 0.3 最小依赖清单

| 来源 | 提供的列 / 作用 |
|---|---|
| `immutable.db.daily_limit` | 池判据 `limit_times`；`prev_close`；`name` 降级 |
| `immutable.db.auction_limit` | `time` / `pct_chg` / `amount` / `bid_p` / `upper_limit`（**唯一权威源**） |
| `immutable.db.stock_basic` → `market_state.stock_names` | `name` |
| `HistCache.float_mv`（Tushare `daily_basic`） | `float_mv` |
| `topic_window`（降级 `events.db.layer` → 同花顺 `ths_member` 概念兜底） | `topics` |
| `events.db` | `reason` / `news` |
| `immutable.db.strategy_score`（`strategy_id = 'first_board_auction'`） | `score` / `seal_prob`（M9 前为 `null`） |
| 聚合层 shm 快照 | `price` / `pct_chg` / `amount`（当日盘中列；见 §0.4） |
| `immutable.db.stock_status` | 历史日期回落；组级四价 `open/high/low` |

**本范围不需要**：`SealSignal` 首触/首封时间（「时间」列走 `auction_limit`，故 §A8 首条缺口
不影响本表）、`consecutive_board`（连板分组）、`BOARD_CAPACITY_*`（容量阈值）、
`tipping_mode`（触板未封板路径）。

## 0.4 待决策：是否保留盘中跟踪

| 选项 | 口径 | 依赖后果 |
|---|---|---|
| ① 纯竞价视图 | 09:25 后冻结，`price` / `pct_chg` / `amount` 全取 `auction_limit` | **不需要 shm、不需要 Rust 改动**；§C 整节废弃 |
| ② 竞价入池 + 盘中跟踪 | 入池靠竞价，盘中列继续随 tick 刷新（= 当前文档口径） | 保留 §C（含 Rust 补 `amount` 槽、竞价时段用 `bid_p1`） |

> **未拍板前**，§A3 与 §C 按选项② 的现状描述保留。若选①，则删除 §C，并把 §A3 中
> #6/#9/#11 的当日来源改为 `auction_limit`（竞价表已允许涨幅降级，见 `groups.build_row`）。

## 0.5 后续任务（文档收敛 → 代码收敛）

> 本次仅收敛**文档范围**；代码仍产出 6 表（`groups.STRATEGY_TABLES`、`EXPECTED_TABLE_IDS`）。

- [ ] `groups.py`：`STRATEGY_TABLES` / `EXPECTED_TABLE_IDS` 收为单表（或保留定义、仅启用首板竞价）
- [ ] `panels.py`：分组布局按单表收窄
- [ ] `columns.py`：**无需改动**——13 列列面与本范围一致，`test_board_columns.py` 保持绿
- [ ] `sources.py`：候选池与逐列读取按 §0.3 收窄
- [ ] `tests/test_board_panels.py` 等 6 表用例同步
- [ ] §0.4 决策落定后同步 §C

---

# A. 看板取数契约（原 board-panels-data-contract.md）

> **范围**：13 列列面与口径**全量适用**（§0.2）。A3「按表差异」列在本范围内只有
> `time_source = auction` 一种取值；`seal` 分支仅历史参考。

## A1. 为什么重写（旧实现的缺陷）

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

## A2. 列口径：代码/名称

看板列面共 **13 列**（"代码/名称"在需求里算一项，实际渲染为两列）：

时间、概念、异动原因、代码、名称、涨幅、得分、封板概率、金额、流值、最新价、竞价涨幅、竞价金额。

## A3. 13 列逐列来源与产出方

单位约定：金额/流值/竞价金额均为**元**（前端 `amount()` 以 1e8 显示"亿"）；
得分为 0-100 分制；封板概率为百分比数值；时间为 `HH:MM:SS`。

| # | 列 | 字段 | 产出方（owner） | 载体 / 读取路径 | 更新时机 | 缺失行为 | 按表差异 |
|---|---|---|---|---|---|---|---|
| 1 | 时间 | `time` | 聚合层 `seal-signal` 封板状态机（首触/首封边沿 emit） | 当日：shm 快照 `first_seal_time`（封板票）；竞价表用 `auction_limit.time`。历史日期或快照段不可用：`immutable.db.stock_status.first_seal_time` / `first_touch_time` | 状态机 emit 事件信号时（**不是每 tick**；触板未封板标的无首触时间，见 A8 缺口） | `null` | **按表**：`time_source=auction` 的两张竞价表取 `auction_limit.time`；`time_source=seal` 的其余 4 表取 `first_seal_time` → `first_touch_time` |
| 2 | 概念 | `topics` | 题材引擎 `SectorEngine.topic_window`（`kpl_concept_cons` 盘前构建） | 内存 `topic_window` 题材名（候选取前 5）→ 按 hot_num 取前 3 | 盘前构建 + 盘中 tick 标 active | 降级 `events.db.layer` → 同花顺概念兜底；仍无 → `[]` | 6 表相同 |
| 3 | 异动原因 | `reason` | 外部事件库 `event-stocks-3d` | `events.db.reason`（`main_id = primary_main_id` 或 `main_id IS NULL`，按 `calendar_day` 降序取最新） | 事件库每日/每小时更新 | `null` | 6 表相同 |
| 4 | 代码 | `code` | 各来源主键派生（ts_code → 6 位） | 各来源 `ts_code` | — | 无代码则整行丢弃 | 6 表相同 |
| 5 | 名称 | `name` | Tushare `stock_basic`（盘前落库） | `immutable.db.stock_basic.name` | 盘前加载 | 降级 `market_state.stock_names` → `daily_limit.name`；仍无 → 6 位代码 | 6 表相同 |
| 6 | 涨幅 | `pct_chg` | 聚合层（shm 快照实时值 / `seal-signal` 事件时点值） | 当日：shm 快照 `pct_chg`（非竞价）或 `bid_p1` 折算（竞价，按 `tick_time_ns` 判定）；历史日期或快照段不可用：`immutable.db.stock_status.pct_chg` | 每 tick（快照）/ 状态机 emit（事件时点值） | 竞价表降级用同源的 `auction_pct`；否则 `null` | **按表**：仅 `time_source=auction` 的两张竞价表降级用 `auction_pct`；`time_source=seal` 的 4 张盘中表保持 `null`（不编造） |
| 7 | 得分 | `score` | **策略计算任务**（`strategy-runtime` 的 `StrategyCode`） | 策略输出端点 → `immutable.db.strategy_score.score` | 每次策略计算任务运行 | `null`（**不编造**） | **按表**：按 `strategy_id = 表 id` 精确匹配，6 张表取 6 个不同策略的打分 |
| 8 | 封板概率 | `seal_prob` | **策略计算任务**（输入含聚合层封板状态信号） | `immutable.db.strategy_score.seal_prob` | 同上 | `null`（**不编造**） | **按表**：同 `score` 行（同一 `strategy_id`） |
| 9 | 金额 | `amount` | 行情 tick `acc_turnover`（累计成交额） | 聚合层 `MarketSnapshotStore` 快照槽 `amount`（偏移 170）→ `snapshot_reader` | 每 tick（仅当日有快照） | `null`（历史日期无快照） | 6 表相同 |
| 10 | 流值 | `float_mv` | Tushare `daily_basic.circ_mv`（本地日频库，单位万元） | `HistCache.data[*].float_mv`（万元）→ 边界换算为元 | 盘前加载（回放按回放日重建） | `null` | 6 表相同 |
| 11 | 最新价 | `price` | 聚合层（shm 快照实时值 / `seal-signal` 事件时点值） | 当日：shm 快照 `price`（非竞价）或 `bid_p1`（竞价，按 `tick_time_ns` 判定）；历史日期或快照段不可用：`immutable.db.stock_status.price` | 每 tick（快照）/ 状态机 emit（事件时点值） | 非正价格按缺失处理 → `null` | 6 表相同 |
| 12 | 竞价涨幅 | `auction_pct` | 09:25 竞价快照 | `immutable.db.auction_limit.pct_chg` =（09:25 撮合价 − 昨收）/ 昨收 | 09:25 落库一次 | `null` | 6 表相同 |
| 13 | 竞价金额 | `auction_amount` | 09:25 竞价快照（tick `acc_turnover` @09:25） | `immutable.db.auction_limit.amount`（元） | 09:25 落库一次 | `null` | 6 表相同 |

**盘中值（涨幅 / 最新价 / 封板状态）的来源优先级**（2026-09-22 修订，见 §C）：

1. **当日且聚合层快照段可用**：`shm 快照`（聚合层 `MarketSnapshotStore`）是**唯一来源**，
   按 `ts_code` 关联；竞价时段（按 `tick_time_ns` 判定）现价取 `bid_p1`、涨幅按 `bid_p1` 折算。
   该票无 tick 时相应列为 `null`，**不回落** `stock_status`（避免把事件时点值当实时值）。
2. **历史日期，或快照段打不开**：回落 `immutable.db.stock_status` 的事件时点值，
   是历史日期的唯一来源。

「按表差异」列：标 **按表** 的列，取值随所属策略表变化；标 `6 表相同` 的列取自同一份 `BoardFacts`，
同一标的出现在多张表时取值必然一致。分派点在 `service/app/board/groups.py` 的 `build_row` /
`_row_time` 与 `StrategyTableSpec.time_source`。

### A3.1 0 与 null 语义

- **0 是合法值**：平盘涨幅（`pct_chg = 0`）、开盘前尚无成交（`amount = 0`）都要照原样展示
  （前端 `0.00%` / `0`），不得当成"没数据"。
- **缺失必须是 null**：来源没有该字段时，落库端写 NULL、读取端返回 `None`、前端显示 `-`。
  **任何一端都不得用 `0.0` 兜底**——`persist_signals` 曾用 `vals.get(key, 0.0)`，
  那会把"没取到"变成"涨幅 0.00%"，属于同一类编造。
- **唯一例外**：`最新价 <= 0` 视为不可用（0 不是合法成交价），按缺失处理；该行没有可用价时
  涨幅一并置空——两者来源同一处，不能只留一个。
- 竞价表在盘中值到达前，涨幅可用**同源**竞价涨幅降级（§A3 #6），这是唯一允许的"用另一列顶替"的情形。

### A3.2 响应信封与非列字段

13 列之外，下列字段同样是前端契约的一部分：

| 字段 | 产出方 | 语义 |
|---|---|---|
| `date` | 请求参数（缺省见 A4「默认交易日」） | 本次查询的**交易日**，回显实际使用的值 |
| `market_time` | 本次全部事实里最大的时间（首封/首触/竞价） | 页面"市场时间"；无数据为空串 |
| `session` | 由 `market_time` 推导 | 集合竞价 / 盘中 / 午间休市 / 收盘 / 无数据。**不得用墙钟**，否则查历史日期时显示的是今天所处时段 |
| `groups[].metrics.open_pct` / `high_pct` / `low_pct` / `close_pct` | `sources.load_day_prices`（载体验体切换：当日内存 tick 快照 → `stock_status` 回落）+ 行内「最新价」 | 组内**可见标的等权平均**的四价相对昨收涨跌幅（%）：开 = mean((open − pre_close)/pre_close)、高 = mean((high − pre_close)/pre_close)、低 = mean((low − pre_close)/pre_close)、收 = mean((price − pre_close)/pre_close)，保留 2 位小数。"收"与行内「涨幅」列同一个价。逐项独立取有效样本（`pre_close > 0` 且该项价格 `> 0`），某项无有效样本返回 `null`（前端 `-`），**不得**用其它列推算 |
| `groups[].metrics.emotion`、`position` | **无口径（恒 null）** | 组级指标暂无业务定义 |
| `groups[].metrics.status` | 固定 `监控中` | 展示态 |
| `tables[].seal_rate` | **前端按可见行自算**（`rows[].is_sealed` 计数 ÷ 可见行数；可见行为 0 → 前端 `-`） | 封板率；后端字段恒 `null` |
| `tables[].count` | 同上 | 可见标的数 |
| `rows[].row_id` | 各来源 ts_code | 行主键（前端选中 / K线抽屉） |
| `rows[].hidden` | **无产出方（恒 false）** | 前端"隐藏记录"开关据此过滤；当前没有来源产出该标记，开关筛不掉任何行 |
| `rows[].is_sealed` | `stock_status.is_sealed`（无该票行 = `false`） | 行级「当前仍封」；供前端算表头封板率 |
| `tables[].prev_pool` | `board/prev_pool.py`（D-1 六张 `*_snapshot` 全量 × D 最新价 / D-1 收盘） | 表级「昨日池今日」：`{avg_pct, updated_at, source}`；口径见 board-contract §3.1 |
| `rows[].news` | `events.db.title`（缺失回落 `topic_name`） | 资讯组"新闻事件"列（替代"异动原因"） |

**刷新语义**：A3 的"每 tick"指**数据源侧**写入频率；端到端当前是**按需拉取**
（前端打开页面或切换日期时请求一次，无轮询、无 SSE 推送），看板是"取数时刻的快照视图"。

## A4. 6 张策略表的归属口径

> **范围**：⚠️ 本范围内**仅第一行 `first_board_auction` 适用**，其余 5 行历史参考。
> 该表的 `time_source = auction`，池判据见 §0.1。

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
全市场快照中已触板/已封板/竞价触板的标的。容量模式与翘板模式也在此集合内筛选——
即「容量达标 ∩ 当日有异动」，与业务确认前不放全市场大市值股进表。

**已知覆盖缺口（触板未封板）**：`stock_status` 只包含**产生过封板/炸板/回封事件**的标的
（聚合层 `SealSignal` 只在状态边沿 emit），`first_touch_time` 也只在事件里带出。因此
"曾触板但从未封板"的标的：`is_touched` 仍成立（由快照价 ≥ 涨停价推出），但**时间列为 null**
——`翘板模式04`（触板 ∧ 未封板）几乎整表如此。2026-09-22 决策：**接受该缺口**，不补首触时间。

**待业务确认**：`翘板模式04`（炸板回落 vs 跌停撬板）与 `容量模式02` 的阈值口径由业务侧给定后
只改 `groups.py` 常量；`容量模式02` 是否要求"有板"同样待确认（当前口径不要求）。

**`daily_limit.trade_date` 语义（写入端）**：键是**该盘前数据所服务的交易日**（即看板 `?date=` 的取值），
不是涨停发生日——09/16 盘前加载的"昨日涨停"按 `trade_date='20260916'` 落库。
写入点有两处：实盘启动（`main.lifespan`，键取 `trade_cal` 的最近交易日）与
回放加载上下文（`market/context.load_for_trade_date`，键取回放日期）。

**默认交易日（读取端）**：`/board/panels` 与看板 SSE 不带 `?date=` 时取 `sources.panels_trade_date()`
= **日历今日**（Asia/Shanghai）。当日无数据（盘前/非交易日）时各表为空，**不回落到上一交易日**；
历史日期需显式传 `?date=YYYYMMDD`。
> 2026-09-30 产品决定，取代旧规则（`daily_limit` / `auction_limit` / `stock_status` 三表 `MAX(trade_date) <= 今日`）。

## A5. 取数链路

> **范围**：收窄到首板竞价表的 13 列（§0.3）。链路里的 `SealSignal` / `seal_event`
> 在本范围内只服务 `is_sealed` / `seal_state`（封板率），**不服务「时间」列**。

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

## A6. 本仓库实施内容

> **范围**：按 §0.3 最小依赖裁剪后再执行；`groups.py` 的 6 表池规则部分出范围（§0.5）。

**读侧（看板）**

- `service/app/board/columns.py`：13 列契约（唯一事实来源，供测试与本文档对齐）。
- `service/app/board/sources.py`：逐列权威来源读取 + 按来源整体降级（不推算数值）；
  `panels_trade_date()` 提供缺省交易日（= 日历今日）。
- `service/app/board/groups.py`：6 张表池规则（策略库替身，常量可配）。
- `service/app/board/panels.py`：组装响应（含 `session` 按数据时间推导）；移除 `scoring.py` / `selectors.py`。

**写侧（产出落地）**

- `service/app/main.py`：注册 `board.router`；实盘启动落 `daily_limit`（键 = 最近交易日）与 `stock_basic`。
- `service/app/persistence/persist_bootstrap.py`：盘前 `daily_limit` / `consecutive_board` / `stock_basic` 落库。
- `service/app/persistence/persist_strategy.py`：策略输出端点记录落库（`strategy_score`）。
- `service/app/market/auction.py`：09:25 竞价快照采集 + 落库（09:30 前落一次）。
- `service/app/market/state.py`：`auction_snapshot` / `prev_limit_up` 内存态（当日降级源）。
- `service/app/market/context.py`：回放加载上下文时落库该日 `daily_limit`。
- `service/app/persistence/persist_signals.py`：封板信号 → `stock_status`；缺失字段写 NULL（§A3.1）。
- `service/app/persistence/snapshot_reader.py`：读取快照槽的 `amount` / `acc_volume` / `tick_time_ns` 等。
- `service/app/persistence/schema.py`：新增 `strategy_score` 表 + `auction_limit` 增量列迁移。

**前端**

- `frontend/app/board/page.tsx`、`frontend/components/board/*`：6 张表 + 资讯组的渲染与交互。
- `frontend/lib/boardTypes.ts`：`BoardRow` 字段与 13 列契约对齐（测试会比对）。
- `frontend/lib/useBoardPanels.ts`：`GET /board/panels?date=`（按需拉取，见 A3.2）。

**测试**

- `service/tests/test_board_columns.py`：列契约 ↔ 本文档 §A2/§A3 ↔ 前端 `BoardRow` 三方比对。
- `service/tests/test_board_panels.py`：分组、逐列取值、按表差异、缺省交易日、响应信封。
- `service/tests/test_board_sources.py`：逐列来源与降级（含"来源缺失保持 null"）。
- `service/tests/test_persist_bootstrap.py` / `test_persist_signals.py`：落库回读、0 与 null 语义。
- `service/tests/test_snapshot_layout.py`：共享内存偏移常量快照（跨仓库 ABI）。

## A7. 聚合层（qsg-aggregation）实施内容

> **范围**：**条件适用**——仅 §0.4 选②（竞价入池 + 盘中跟踪）时需要；选① 则整节出范围。

- `crates/quote-ingest/src/snapshot_store.rs`：快照槽含 `amount`（f64，累计成交额，元）与
  `acc_volume`（i64，累计成交量，股），偏移 170 / 178，落在 256B 槽内；
  属于"信号读写中转"的原始字段搬运，不做任何计算。`price` / `pct_chg` 仍是**原始 last_price 口径**
  （竞价/非竞价的判断与展示计算在 Python 侧，issue #55）。

**同步发布约束（硬要求）**：Meta 区没有版本字段，槽布局是两侧共享的 ABI——
Rust 改布局与 Python 改偏移必须**同批发布**，否则 Python 会静默读到 0 而不是报错。
`service/tests/test_snapshot_layout.py` 固定了 Python 侧偏移常量，单侧改动会被拦下。

## A8. 尚未落地（需其它里程碑 / 跨仓库）

> **范围**：首条「首触时间跨仓库 emit」与本范围**无关**——首板竞价表 `time_source = auction`，
> 不读首触/首封时间；`score` / `seal_prob`（M9）与「落库端 0.0 兜底」仍适用。

- **首触时间（跨仓库）**：`seal-signal` 在首触边沿额外 emit 一条事件（建议 `event_code = 4.0`），
  Python 侧 `persist_signals` 只 UPSERT `stock_status`（写 `first_touch_time`）。
  **2026-09-22 决策：接受"触板未封板票时间列为空"，本次不实施。**
- **落库端 0.0 兜底**：`persist_signals` 已改为缺字段写 NULL；但聚合层在 `pre_close <= 0` 时仍会
  下发 `pct_chg = 0.0`（`seal-signal/src/lib.rs`），看板会把"不可计算"显示成平盘——
  需聚合层在昨收不可用时**不下发**该字段。
- `score` / `seal_prob`：需要 M9 打板领域策略库产出，当前返回 `null`，看板显示 `-`。
- 策略输出端点的网络接入（M4）：`persist_strategy` 已提供落库入口，端到端路由待接。
- `consecutive_board` 表（进板阶段）当前与 `daily_limit` 同源写入，M9 由策略计算任务接管。
- 历史日期若从未经过 A6 的两个落库点，`daily_limit` 为空，连板/首板分组会退化为"一律按首板"。
- `rows[].hidden` 没有产出方（策略/人工屏蔽未定），前端"隐藏记录"开关无效。
- 实时刷新（轮询或 SSE）未接：端到端是按需拉取（§A3.2）。

---

# B. 竞价列来源决策（原 auction-snapshot-v2.md）

> **⚠ 已废止（2026-09）**：本节的「不做 `first_board_auction_snapshot` 新表、锁存留在 Python
> `market/auction.py`」决定已被推翻。现行实现为 **shm 行情快照 → `first_board_auction_snapshot` 表 →
> `GET /board/first-board-auction` 只读表**，见 `docs/design/board/board-contract.md` §6。本节保留为决策演进记录。

> **范围**：**全量适用**，且在本范围内是首板竞价表的**唯一权威源**——入池判据与
> `time` / `pct_chg` / `auction_pct` / `auction_amount` 均取 `auction_limit`（§0.3）。

> 本节保留原文档中与看板竞价列相关的决策。原文档的其余内容（`first_board_auction_snapshot`
> 新表方案、采集/落库函数）**未实施**，随原文件删除，需要时另行立项。

## B1. 决策记录（方案 A）

原草案设想把"首次有效竞价 tick"锁存到 qsg 共享内存（Rust）再同步入库；审核后改为**方案 A**：

| 决策 | 结论 |
|---|---|
| 锁存位置 | **留在 Python（`market/auction.py`）**；live/replay 共用 `QuoteControl`，下沉 Rust shm 无收益 |
| 快照表位置 | **monitor 进程的 `immutable.db`** |
| `price` / `pct_chg` | **保持现有回落链**：当日读 shm、不可用回落 `immutable.db.stock_status`；历史日期靠它。不得改成"无有效价 → null" |
| `trade_date` 来源 | 读取方推导，**不来自 shm**（shm Meta 无交易日字段） |
| 共享内存 ABI | **零改动**（不新增 shm 字段） |

被否决的方案 B（Rust shm 锁存 + monitor 从 shm 同步）需额外解决 shm Meta 无交易日、
ABI 槽位余量与既存漂移、`[09:25,09:30)` 窗口在 `--speed N` 回放下不可靠等问题，收益不成立。

> 注：§B1 的"共享内存 ABI 零改动"指**竞价快照**路径；§C 为看板盘中列补写 `amount` 槽
> 属于行情搬运，不与本决策冲突。

## B2. 竞价列当前来源

- `auction_pct` / `auction_amount` / 竞价表的 `time`：**`immutable.db.auction_limit`**
  （09:25 撮合价 vs 昨收、09:25 累计成交额），当日未落库时降级 `market_state.auction_snapshot`。
- 首板竞价01 入池判据 `groups._auction_at_limit`：`daily_limit.limit_times == 0`
  ∧ `auction_bid_p >= auction_upper_limit`（均取自 `auction_limit` 同一行，不判 `auction_bid_v`）。
- 本章节不改变 A3 #12/#13 的语义。

---

# C. 盘中列改走共享内存（2026-09-22 设计）

> **范围**：**条件适用**——仅 `price` / `pct_chg` / `amount` 三列适用于首板竞价表；
> `first_seal_time`（该表「时间」列走 `auction_limit`）、`seal_state` / `seal_amount` 部分出范围。
> **§C1 问题②（竞价时段跳过 shm）恰是本表的核心痛点**：首板竞价表的价值全在 09:25 竞价时刻。
> 整节是否实施取决于 §0.4（选① 则废弃本整节）。

## C1. 背景与问题

看板 13 列中，当日盘中列理论上优先读聚合层 `MarketSnapshotStore`
（`/dev/shm/qsg_aggregation_snapshot`），但实际运行中存在三处问题：

1. **共享内存读不到，静默回落 immutable.db。** 服务与 quote-ingest 不同用户
   （`/dev/shm/shmem_*` 归 huajun 且 `0600`），日志持续报
   `snapshot reader: 打开失败 ... Permission denied`，`load_market_snapshot()` 返回 `{}`，
   于是 `price / pct_chg` 全部回落 `immutable.db.stock_status` 的**封板事件时点值**。
2. **竞价时段会主动跳过共享内存。** 槽里 `price` 是原始 `last_price`，集合竞价
   （09:15–09:25）为 0；`_build_facts` 的 `_usable_price` 判据因此判定快照不可用，
   整行回落 `stock_status`。`/market/stocks` 已有 issue #55 的竞价处理（按 `tick_time_ns`
   用 `bid_p1`），但 `board/sources.py` 没有。
3. **金额列在共享内存里从未被写入。** Python `snapshot_reader.py` 按偏移 170/178 读
   `amount / acc_volume`，`test_snapshot_layout.py` 也已断言；但本地 `snapshot_store.rs`
   从未定义/写入这两个槽位，金额列恒读到 `0.0`。

## C2. 已确认的决策

| 项 | 决策 |
|---|---|
| 范围 | **盘中列走共享内存**：`price / pct_chg / amount / time(封板票) / 封板状态(is_sealed, seal_state, seal_amount)` |
| 权限 | 后续以**同一用户**运行 service 与 quote-ingest（不改代码） |
| 候选池 | 连板/首板依赖「昨日涨停」，共享内存没有，**继续用 `immutable.db.daily_limit`** 等 |
| 金额 | 按「本地 Rust 缺 amount，需补写」处理 |
| 首触时间 | **不**加入共享内存；「触板未封板」类票的「时间」列允许为空（前端 `-`） |
| 组级四价 `open/high/low` | 该三列共享内存槽没有 → 当日取 Python 内存 tick 快照 `market_state.tick_cache`（原始 tick 的 open/high/low/pre_close，全市场覆盖），历史/快照缺失时回落 `stock_status` |
| 来源切换粒度 | **按来源整体切换**：快照段可用时，当日盘中列一律取共享内存，无 tick 即 null，不逐票回落 |

## C3. 目标与非目标

**目标**：当日（live）的盘中列实时来自 `MarketSnapshotStore`，按 `ts_code` 关联，
不依赖 `immutable.db`；历史日期行为不变。

**非目标（仍走各自权威源）**：候选池（`daily_limit` 等）、`auction_pct`/`auction_amount`
（`auction_limit`）、`name`、`float_mv`、`topics`、`reason`/`news`、`score`/`seal_prob`、
组级 `open/high/low`（`stock_status`）。

## C4. 实现

### C4.1 Rust：`qsg-aggregation/crates/quote-ingest/src/snapshot_store.rs`

1. 常量区（`OFF_ASK_V2 = 162` 之后）补两个：

```rust
const OFF_AMOUNT: usize = 170;      // f64 累计成交额（元）—— 看板「金额」列
const OFF_ACC_VOLUME: usize = 178;  // i64 累计成交量（股）
```

2. `update_tick()` 在写 `OFF_ASK_V2` 之后追加：

```rust
Self::write_f64(p, OFF_AMOUNT, tick.acc_turnover);   // hlib Tick 字段名为 acc_turnover
Self::write_i64(p, OFF_ACC_VOLUME, tick.acc_volume);
```

3. 文件头槽布局注释补上 `amount f64 | acc_volume i64`（170/178）。

要点：

- hlib `Tick` 字段是 `acc_turnover`（见 `convert.rs:64` 的
  `acc_turnover: raw.acc_turover as f64`）与 `acc_volume`（`.SH` 已 `//100`）。
- **Python 侧零改动**：`snapshot_reader.py` 已按 170/178 读，`test_snapshot_layout.py`
  已断言这两个偏移，补上 Rust 即天然对齐。
- 本地无 hlib_rs + Rust 工具链，需在 ECS 上构建发布。

### C4.2 Python：`service/app/board/sources.py`

#### （1）`load_market_snapshot` 区分「段不可用」与「段为空」

```python
def load_market_snapshot() -> dict[str, dict[str, Any]] | None:
    """聚合层全市场快照（共享内存）。含 amount（累计成交额，元）。

    返回 None = 快照段打不开（服务整体降级到 stock_status）；
    返回 {}   = 段可用但当前无快照（盘中列按缺失处理，不回落）。
    """
    from ..persistence.snapshot_reader import MarketSnapshotReader

    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return None
    try:
        return reader.read_snapshots()
    except Exception as exc:  # noqa: BLE001
        logger.warning("board: 读取共享内存快照失败: %s", exc)
        return None
    finally:
        reader.close()
```

#### （2）新增竞价判定 + 快照盘中口径（与 `market/router.py` 同源）

```python
def _is_auction_time(ns: int) -> bool:
    """集合竞价 09:15–09:25 / 收盘竞价 14:57–15:00（与 market/router 同口径）。"""
    if ns <= 0:
        return False
    secs = ns // 1_000_000_000
    morning = 9 * 3600 + 15 * 60 <= secs < 9 * 3600 + 25 * 60
    afternoon = 14 * 3600 + 57 * 60 <= secs < 15 * 3600
    return morning or afternoon


def _snapshot_intraday(snap: dict[str, Any]) -> dict[str, Any]:
    """市场快照槽 → 看板盘中口径（竞价用 bid_p1，非竞价用 last_price）。"""
    is_auction = _is_auction_time(int(snap.get("tick_time_ns") or 0))
    bid_p1 = _number(snap.get("bid_p1"))
    pre_close = _number(snap.get("pre_close"))
    if is_auction and bid_p1 is not None and bid_p1 > 0:
        price = bid_p1
        pct_chg = (bid_p1 - pre_close) / pre_close * 100.0 if pre_close and pre_close > 0 else None
    else:
        price = _number(snap.get("price"))
        pct_chg = _number(snap.get("pct_chg"))
    if price is not None and price <= 0:
        price = None
    if price is None:
        pct_chg = None  # 同源：没有可用价则涨幅一并置空（契约 A3.1）
    return {
        "price": price,
        "pct_chg": pct_chg,
        "amount": _number(snap.get("amount")),
        "upper_limit": _number(snap.get("upper_limit")),
        "pre_close": pre_close,
        "seal_amount": _number(snap.get("seal_amount")),
        "seal_state": str(snap.get("seal_state") or ""),
        "is_sealed": bool(snap.get("is_sealed")),
        "first_seal_time": str(snap.get("first_seal_time") or ""),
    }
```

#### （3）`collect` 传 `None`/dict，并据此切换

```python
    snapshot = load_market_snapshot() if live else None      # None = 不用快照
    ...
    live_snapshot = snapshot or {}
    for ts, snap in live_snapshot.items():
        upper = _number(snap.get("upper_limit")) or 0.0
        price = _number(snap.get("price")) or 0.0
        bid = _number(snap.get("bid_p1")) or 0.0
        if snap.get("is_sealed") or snap.get("seal_state") or (upper > 0 and max(price, bid) >= upper):
            watch.add(ts)
    ...
        facts.append(_build_facts(ts_code, prev_limit, names, auction, status, snapshot, float_mv, scores, events))
```

候选池只多一条「竞价 `bid_p1` 触板」的加入条件，其余不变。

#### （4）重写 `_build_facts`（整体替换）

```python
def _build_facts(
    ts_code: str,
    prev_limit: dict[str, dict[str, Any]],
    names: dict[str, str],
    auction: dict[str, dict[str, Any]],
    status: dict[str, dict[str, Any]],
    snapshot: dict[str, dict[str, Any]] | None,
    float_mv: dict[str, float],
    scores: dict[tuple[str, str], dict[str, float | None]],
    events: dict[str, dict[str, Any]],
) -> BoardFacts:
    """合并单只标的各来源字段；盘中列按来源整体切换（契约 A3）。

    - snapshot 非 None（当日且快照段可用）：价/涨幅/金额/涨停价/昨收/封板状态/首封时间
      全部取共享内存；该票无 tick → 相应列为 null，**不回落 stock_status**。
    - snapshot 为 None（历史日期或快照段打不开）：回落 stock_status 事件时点值。
    - 组级四价 open/high/low 取当日内存 tick 快照（`market_state.tick_cache`）；该标的不在内存时回落 stock_status。
    """
    prev = prev_limit.get(ts_code, {})
    seal = status.get(ts_code, {})
    auc = auction.get(ts_code, {})
    event = events.get(ts_code, {})

    def day_price(key: str) -> float | None:
        value = _number(seal.get(key))
        return value if value is not None and value > 0 else None

    if snapshot is not None:
        snap = _snapshot_intraday(snapshot.get(ts_code, {}))
        price = snap["price"]
        pct_chg = snap["pct_chg"]
        amount = snap["amount"]
        upper_limit = snap["upper_limit"]
        seal_amount = snap["seal_amount"]
        seal_state = snap["seal_state"]
        is_sealed = snap["is_sealed"]
        first_seal_time = snap["first_seal_time"]
        first_touch = ""  # 快照槽无首触时间；触板未封板票「时间」列留空（已确认接受）
        prev_close = _first(snap["pre_close"], seal.get("pre_close"), prev.get("close"))
    else:
        price = _first(seal.get("price"))
        if price is not None and price <= 0:
            price = None
        pct_chg = _first(seal.get("pct_chg")) if price is not None else None
        amount = None
        upper_limit = _first(seal.get("upper_limit"))
        seal_amount = _first(seal.get("seal_amount"))
        seal_state = str(seal.get("seal_state") or "")
        is_sealed = bool(seal.get("is_sealed"))
        first_seal_time = str(seal.get("first_seal_time") or "")
        first_touch = str(seal.get("first_touch_time") or "")
        prev_close = _first(seal.get("pre_close"), prev.get("close"))

    is_touched = bool(first_touch) or is_sealed or (
        price is not None and upper_limit is not None and upper_limit > 0 and price >= upper_limit
    )

    return BoardFacts(
        ts_code=ts_code,
        code=ts_code.split(".")[0],
        name=names.get(ts_code) or str(prev.get("name") or "") or ts_code.split(".")[0],
        prev_limit_times=_int(prev.get("limit_times")),
        prev_limit_type=str(prev.get("limit_type") or ""),
        prev_close=prev_close,
        float_mv=float_mv.get(ts_code),
        auction_price=_number(auc.get("bid_p")),
        auction_upper_limit=_number(auc.get("upper_limit")),
        auction_pct=_number(auc.get("pct_chg")),
        auction_amount=_number(auc.get("amount")),
        auction_time=str(auc.get("time") or "") or None,
        price=price,
        pct_chg=pct_chg,
        open=day_price("open"),
        high=day_price("high"),
        low=day_price("low"),
        amount=amount,
        upper_limit=upper_limit,
        seal_amount=seal_amount,
        seal_state=seal_state,
        is_sealed=is_sealed,
        is_touched=is_touched,
        first_touch_time=first_touch,
        first_seal_time=first_seal_time,
        zhaban_count=_int(seal.get("zhaban_count")),
        topics=load_topics(ts_code) or list(event.get("topics") or []),
        reason=event.get("reason"),
        news=event.get("news"),
        strategy_scores={sid: dict(value) for (code, sid), value in scores.items() if code == ts_code},
    )
```

**不改动**：`groups._row_time()`（触板未封板票自然 `None` → 前端 `-`）、`panels.py`、
`persist_signals.py`、`columns.py`、前端各文件。

### C4.3 测试：`service/tests/test_board_sources.py`

1. 所有「期望回落 `stock_status`」的用例：把
   `monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})` 改为 `lambda: None`
   （`{}` 现在语义为「段可用但空」）。
2. `test_unusable_snapshot_price_does_not_shadow_stock_status` 语义反转 →
   改名 `test_snapshot_without_usable_price_yields_null`：快照段可用、该票 `price=0`，
   期望 `price is None`、`pct_chg is None`（不再回落）。
3. `test_zero_pct_change_is_kept`：保留（快照 `pct_chg=0.0` → `0.0`）。
4. 新增：
   - `test_snapshot_segment_unavailable_falls_back_to_stock_status`（`None` +
     `stock_status` 有值 → 用 `stock_status`）；
   - `test_auction_uses_bid_p1_from_snapshot`（`tick_time_ns` 落在 09:15–09:25，
     `price=0, bid_p1=11, pre_close=10` → `price==11`、`pct_chg==10.0`）；
   - `test_first_seal_time_comes_from_snapshot`。
5. `test_snapshot_layout.py` **不用改**（金额偏移本就匹配）。

## C5. 部署与验收

**部署**

1. ECS 上 `cargo build --release -p quote-ingest`（依赖 hlib_rs、live-quote 同级路径）。
2. 以**同一用户**启动 quote-ingest 与 service。

**验收**

1. 服务日志不再出现 `snapshot reader: 打开失败 ... Permission denied`。
2. `/board/panels?date=<今日>` 与 `/market/stocks` 同一 `ts_code`：`price / pct_chg`
   一致（竞价时段都应等于 `bid_p1`）。
3. `amount` 非 null 且随 tick 增长（验证偏移 170/178 已写入）。
4. 历史日期（如 `?date=20260917`）行为不变（仍读 `stock_status`）。

## C6. 遗留项 / 后续

- `first_touch_time` 仍未落共享内存，触板未封板票「时间」列为 `-`（本设计接受）。
  若要补，需在 Rust 侧首触边沿 emit 事件（跨仓库 ABI 变更，本设计未纳入）。
- 组级四价 `open/high/low` 当日取 Python 内存 tick 快照（原始 tick 字段，无需改共享内存槽）；历史日期回落 `stock_status`（否则无样本 → 前端 `-`）。
- `rows[].hidden` 仍无产出方；实时刷新（轮询/SSE）仍未接，端到端按需拉取。
- `immutable.db.auction_limit` 退役时机未定（当前仍是竞价列权威源，见 §B）。

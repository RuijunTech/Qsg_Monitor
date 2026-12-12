# 看板（SSE `GET /board/first-board-auction/stream`）取数契约 + 首板竞价快照

> 本文件**取代** `docs/design/board-panels-data-contract.md`（已退役），是看板 13 列口径与
> 首板竞价快照设计的**唯一来源**。术语见 `CONTEXT.md`；架构见 `docs/plan_20260907.md`。
>
> **代码单一事实来源**：`service/app/board/columns.py`（列契约）、`sources.py`（逐列取数）、
> `groups.py`（表归属）、`panels.py`（组装）。
> **测试守护**：`tests/test_board_columns.py`（列契约 ↔ 本文件 §2 ↔ 前端 `BoardRow` 三方比对）、
> `tests/test_board_panels.py`（6 表 id/表名/分组 ↔ 本文件 §3）。
>
> **范围与状态**
>
> | 章节 | 内容 | 状态 |
> |---|---|---|
> | §1–§3 | 现行契约（列面、逐列口径、信封、6 表归属） | **已实现，测试守护** |
> | §4 | 首板竞价快照旧设计（数据源 / 锁存 / 落库 / 读链） | **已废止，被 §6 取代** |
> | §4.9 | §4 对 §2 契约的变更清单 | **已废止**（改为 §6.4） |
> | §6 | 首板竞价01 新端点（shm → 表 → 只读表） | **已实现，测试守护** |
> | §6.14 | 按交易日读库（历史视图，`/board/dates` + `/board/panels`） | **已实现，测试守护** |
> | §6.15 | 首次触板/炸板日志页（`/board/limit-up-log*`） | **已实现，测试守护**（详见 `board-limit-up-log-page.md`） |
>
> 历史文档：`docs/design/board/board-intraday-shm.md`（2026-09-22 的三文档合并稿）——其内容已按主题
> 拆入本文件与 `docs/remaining_todos_20260916.md`，待归档。

---

## 1. 列口径：代码/名称

看板列面共 **13 列**（"代码/名称"在需求里算一项，实际渲染为两列）：

时间、概念、异动原因、代码、名称、涨幅、得分、封板概率、金额、流值、最新价、竞价涨幅、竞价金额。

> **列 7/8（得分/封板概率）口径已切换（2026-10-20）**：两列改为多模型列配置驱动
> （`board_model_column`，默认 seed 即 `limit_up_v1.score/.seal_prob`），基础列余 11 列；
> 行数据新增 `model_values`，响应新增 `columns`。详见
> `docs/design/score/multi-model-score-board-requirements.md` §6；本表两行的"载体"以该文为准。

---

## 2. 13 列逐列来源与产出方

> **本表是现行口径**（与 `columns.py` 一致，`test_board_columns.py` 逐列比对）。
> 首板竞价快照设计将引起的变更见 §4.9。

单位约定：金额/流值/竞价金额均为**元**（前端 `amount()` 以 1e8 显示"亿"）；
得分为 0-100 分制；封板概率为百分比数值；时间为 `HH:MM:SS`。

| # | 列 | 字段 | 产出方（owner） | 载体 / 读取路径 | 更新时机 | 缺失行为 | 按表差异 |
|---|---|---|---|---|---|---|---|
| 1 | 时间 | `time` | 聚合层 `seal-signal` 封板状态机（首触/首封边沿 emit） | `immutable.db.stock_status.first_seal_time` / `first_touch_time`；竞价表用 `auction_limit.time` | 状态机 emit 事件信号时（**不是每 tick**；触板未封板标的不落库首触时间，见 §3 缺口） | `null` | **按表**：`time_source=auction` 的两张竞价表取 `auction_limit.time`；`time_source=seal` 的其余 4 表取 `first_seal_time` → `first_touch_time` |
| 2 | 概念 | `topics` | 题材引擎 `SectorEngine.topic_window`（`kpl_concept_cons` 盘前构建） | 内存 `topic_window` 题材名（候选取前 5）→ 按 hot_num 取前 3 | 盘前构建 + 盘中 tick 标 active | 手工补录 `service/data/manual_topics.csv`（一行一只，覆盖 `events.db.layer`）→ 降级 `events.db.layer`（占位符如 `** **` 按 NULL，不占概念位、不阻断降级）→ 降级同花顺概念板块 `ths_member`（泛标签过滤，按 `events.reason` 相关度重排，最多 3 个；无概念时用行业）→ 仍无 → `[]` | 6 表相同 |
| 3 | 异动原因 | `reason` | Tushare `limit_list_ths` 涨停池 / `kpl_list`（盘前落库） | `immutable.db.stock_basic.lu_desc`（启动时取当日，空则回退上一交易日；同日先 `limit_list_ths` 后 `kpl_list`） | 启动时一次 | 降级 `events.db.reason`；仍无 → `null` | 6 表相同 |
| 4 | 代码 | `code` | 各来源主键派生（ts_code → 6 位） | 各来源 `ts_code` | — | 无代码则整行丢弃 | 6 表相同 |
| 5 | 名称 | `name` | Tushare `stock_basic`（盘前落库） | `immutable.db.stock_basic.name` | 盘前加载 | 降级 `market_state.stock_names` → `daily_limit.name`；仍无 → 6 位代码 | 6 表相同 |
| 6 | 涨幅 | `pct_chg` | 聚合层（shm 快照实时值 / `seal-signal` 事件时点值） | shm 快照 `pct_chg`（仅当日、每 tick）；无快照或无可用价时回落 `immutable.db.stock_status.pct_chg` | 每 tick（快照）/ 状态机 emit（事件时点值） | 竞价表降级用同源的 `auction_pct`；否则 `null` | **按表**：仅 `time_source=auction` 的两张竞价表降级用 `auction_pct`；`time_source=seal` 的 4 张盘中表保持 `null`（不编造） |
| 7 | 得分 | `score` | **策略计算任务**（Runner） | `immutable.db.strategy_score.score`（只读 `release_id` 非空行） | 每轮打分产出 | `null`（**不编造**） | **6 表共用**：同一生效链路的结果；同一代码多行时取 `activation_seq` 最新 |
| 8 | 封板概率 | `seal_prob` | **策略计算任务**（同上） | `immutable.db.strategy_score.seal_prob`（与 `score` 同一来源行） | 同上 | `null`（**不编造**） | **6 表共用**：与 `score` 同一行 |
| 9 | 金额 | `amount` | 行情 tick `acc_turover`（累计成交额） | 聚合层 `MarketSnapshotStore` 快照槽 `amount` → `snapshot_reader` | 每 tick（仅当日有快照） | `null`（历史日期无快照） | 6 表相同 |
| 10 | 流值 | `float_mv` | Tushare `daily_basic`（HTTP API，盘前拉取；`circ_mv` 万元 / `float_share` 万股） | **当日**：`HistCache.data[*].float_share` × 最新价（`circ_mv` 盘中未发布）；无股本/无现价回落基准日 `circ_mv`；**历史日期**：当日 `circ_mv`（均换算为元） | 盘前加载（回放按回放日重建） | 无股本且无 `circ_mv` → `null` | 6 表相同 |
| 11 | 最新价 | `price` | 聚合层（shm 快照实时值 / `seal-signal` 事件时点值） | shm 快照 `price`（仅当日、每 tick）；无快照或无可用价时回落 `immutable.db.stock_status.price` | 每 tick（快照）/ 状态机 emit（事件时点值） | 非正价格按缺失处理 → `null` | 6 表相同 |
| 12 | 竞价涨幅 | `auction_pct` | 09:25 竞价快照 | `immutable.db.auction_limit.pct_chg` =（09:25 撮合价 − 昨收）/ 昨收 | 09:25 落库一次 | `null` | 6 表相同 |
| 13 | 竞价金额 | `auction_amount` | 09:25 竞价快照（tick `acc_turover` @09:25） | `immutable.db.auction_limit.amount`（元） | 09:25 落库一次 | `null` | 6 表相同 |

**盘中值（涨幅 / 最新价）的来源优先级**：**按来源整体切换**，不逐字段拼两个口径——

1. `shm 快照`（聚合层 `MarketSnapshotStore`）：仅 `?date=` 为当日时启用、每 tick 更新，**实时值的权威源**；
2. `immutable.db.stock_status`：`seal-signal` 在封板状态边沿（首封/炸板/回封）emit 时写入的
   **事件时点值**，既是历史日期的唯一来源，也是快照不可用（尚无 tick、`price <= 0`）时的降级源。

即 live 读快照、历史读 `stock_status`，同一行不会出现"价格来自快照、涨幅来自事件时点"的混口径。
快照优先的根因是 `stock_status` **不随每 tick 更新**（聚合层只在状态边沿 emit）。

**竞价价的两个口径**：竞价快照的 `bid_p` 存 09:25 的买一价（`bid_p1`），用于判定"竞价价 ≥ 涨停价"
（竞价表入池口径）；`pct_chg` 用 09:25 撮合价（`price`，缺失回落 `bid_p1`）算涨幅。
两者是同一时刻的两个字段，分别服务"入池判定"与"展示涨幅"，不得互相替代。

`auction_limit.open_price`（2026-12-02 增列）存 09:25 **撮合价**（= 当日开盘价，缺失记 NULL），
与 `bid_p` 分开存：盘中表「竞价涨停 + 开盘即涨停」的排除判据要用撮合价（`open_price >= upper_limit`），
不能用买一价冒充；判断逻辑见 §6「盘中表排除」。

「按表差异」列：标 **按表** 的列，取值随所属策略表变化；标 `6 表相同` 的列取自同一份 `BoardFacts`，
同一标的出现在多张表时取值必然一致。分派点在 `service/app/board/groups.py` 的 `build_row` /
`_row_time` 与 `StrategyTableSpec.time_source`。

### 2.1 0 与 null 语义

- **0 是合法值**：平盘涨幅（`pct_chg = 0`）、开盘前尚无成交（`amount = 0`）都要照原样展示
  （前端 `0.00%` / `0`），不得当成"没数据"。
- **缺失必须是 null**：来源没有该字段时，落库端写 NULL、读取端返回 `None`、前端显示 `-`。
  **任何一端都不得用 `0.0` 兜底**——`persist_signals` 曾用 `vals.get(key, 0.0)`，
  那会把"没取到"变成"涨幅 0.00%"，属于同一类编造。
- **唯一例外**：`最新价 <= 0` 视为不可用（0 不是合法成交价），按缺失处理；该行没有可用价时
  涨幅一并置空——两者来源同一处，不能只留一个。
- 竞价表在盘中值到达前，涨幅可用**同源**竞价涨幅降级（§2 #6），这是唯一允许的"用另一列顶替"的情形。

### 2.2 响应信封与非列字段

13 列之外，下列字段同样是前端契约的一部分：

| 字段 | 产出方 | 语义 |
|---|---|---|
| `date` | 请求参数（缺省见 §3「默认交易日」） | 本次查询的**交易日**，回显实际使用的值 |
| `market_time` | 本次全部事实里最大的时间（首封/首触/竞价） | 页面"市场时间"；无数据为空串 |
| `session` | 由 `market_time` 推导 | 集合竞价 / 盘中 / 午间休市 / 收盘 / 无数据。**不得用墙钟**，否则查历史日期时显示的是今天所处时段 |
| `groups[].metrics.open_pct` / `high_pct` / `low_pct` / `close_pct` | `sources.load_day_prices`（载体验体切换：当日内存 tick 快照的 `open`/`high`/`low`/`pre_close` → `stock_status` 回落）+ 行内「最新价」 | 组内**可见标的等权平均**的四价相对昨收涨跌幅（%）：开 = mean((open − pre_close)/pre_close)、高 = mean((high − pre_close)/pre_close)、低 = mean((low − pre_close)/pre_close)、收 = mean((price − pre_close)/pre_close)，保留 2 位小数。"收"与行内「涨幅」列同一个价。逐项独立取有效样本（`pre_close > 0` 且该项价格 `> 0`），某项无有效样本返回 `null`（前端 `-`），**不得**用其它列推算。读路径为看板 SSE，同一实现 `sources.group_metrics`；在 6 表 merge 后重算，避免漏掉同组另一张表的标的 |
| `groups[].metrics.emotion`、`position` | **无口径（恒 null）** | 组级指标暂无业务定义；旧实现用组内平均涨幅冒充"高开低收"，已移除。待业务给定口径后补齐 |
| `groups[].metrics.status` | 固定 `监控中` | 展示态 |
| `tables[].seal_rate` | **前端按可见行自算**（`rows[].is_sealed` 计数 ÷ 可见行数，保留 1 位小数；可见行为 0 → 前端 `-`） | 后端字段恒 `null`，不再由 `groups.build_tables` 产出；分母与表头「N 只」同口径（含「隐藏跌破行」「隐藏涨停」过滤） |
| `tables[].count` | 同上 | 可见标的数 |
| `rows[].row_id` | 各来源 ts_code | 行主键（前端选中 / K线抽屉） |
| `rows[].hidden` | **无产出方（恒 false）** | 前端"隐藏记录"开关据此过滤；当前没有来源产出该标记，开关筛不掉任何行 |
| `rows[].is_sealed` | `immutable.db.stock_status.is_sealed`（首封/回封=1、炸板=0；无该票行 = `false`） | 行级「**当前仍封**」（炸板后为 `false`，不是"当日曾封"）；供前端算表头封板率，非 13 列之一 |
| `rows[].upper_limit` | `sources.load_limit_states`：当日 `market_state.tick_cache.upper_limit` → `stock_status.upper_limit` 回落；历史日期只用 `stock_status` | 涨停价（元）；`<= 0` 按缺失返回 `null`。供水端「隐藏涨停」过滤，非 13 列之一 |
| `rows[].seal_amount` | 同上：当日 `tick_cache.seal_amount`（每 tick 重算 `bid_p1 × bid_v1`）→ `stock_status.seal_amount` 回落；历史日期只用 `stock_status` | 封单金额（元）。**当日实时、历史为封板事件时点值**（`stock_status` 只在边沿写）；`0` = 当前无封单、`null` = 无记录。供水端「隐藏涨停」（`price >= upper_limit` 且 `seal_amount > 30,000,000` 元，阈值前端硬编码）过滤，非 13 列之一 |
| `tables[].prev_pool` | `board/prev_pool.py`（D-1 六张 `*_snapshot` 全量 × D 最新价 / D-1 收盘） | 表级「**昨日池今日**」：`{avg_pct, updated_at, source}`；`avg_pct` = D 有效样本等权平均涨幅（%），无数据 `null`；`source ∈ live/stored/kline`；详见 §3.1 |
| `rows[].news` | `events.db.title`（缺失回落 `topic_name`） | 资讯组"新闻事件"列（替代"异动原因"） |

**组级「高开低收」的两条已知局限**（来自取数源 `stock_status` 的写入时机，不是实现缺陷）：

1. `stock_status` 只在封板状态边沿（首封/炸板/回封）emit 时更新，所以 `high`/`low` 是**事件时点值**，
   不是当日最终最高/最低价；`open` 是当日开盘价（首个 tick 后固定），不受影响。
2. 从未封板的标的（只触板）没有 `stock_status` 行，会被整组统计跳过——早盘竞价阶段（09:25~首封前）
   该组可能尚无有效样本，四项显示 `-`，这是"不兜底"的预期表现。

**刷新语义**：§2 的"每 tick"指**数据源侧**写入频率；端到端当前是**按需拉取**
（前端打开页面或切换日期时请求一次，无轮询、无 SSE 推送），看板是"取数时刻的快照视图"。
实时刷新通道见 §5。

---

## 3. 看板表（6 张策略表 + 1 张固定来源表）的归属口径

6 张表是 **6 个展示 / 归属池**，不再等价于 6 个打分策略。2026-10-10 决策：当前只有一个策略，6 张表的 `score / seal_prob` 共用该策略结果，不伪造表级
`strategy_id`。读取口径只有一条：读 `strategy_score` 中 `release_id` 非空的行（Runner 产出）。
旧进程内打分（`strategy_id='limit_up_v1'`、`release_id` 为空）实现已删除，其历史行不再参与展示；
`strategy_id` 只是命名空间（`limit_up_runner` / `limit_up`），不作为看板读取条件。标的池仍由 `board/groups.py` 的规则产出；
未来出现真实多策略时，再为每张表引入独立策略输出。

| 表 id | 表名 | 分组 | 池规则（替身口径） |
|---|---|---|---|
| `first_board_auction` | 首板竞价01 | 首板组 | 昨日未涨停（`stock_last_limit.is_limit_up = 0`）且 09:25 竞价价 ≥ 涨停价 |
| `first_board_intraday` | 首板盘中03 | 首板组 | 昨日未涨停 且 今日曾触板（盘中启动）且 **非「竞价涨停 + 开盘即涨停」** |
| `consecutive_auction` | 连板竞价05 | 连板组 | 昨日涨停（`stock_last_limit.is_limit_up = 1`）且 09:25 竞价价 ≥ 涨停价 |
| `consecutive_intraday` | 连板盘中06 | 连板组 | 昨日涨停 且 今日曾触板 且 **非「竞价涨停 + 开盘即涨停」** |
| `tipping_mode` | 翘板模式04 | 容量组 | **今日曾跌停（`low <= lower_limit`）∧ 已撬开（最新价 > 跌停价）**（2026-09 重新定义；旧口径”涨停触板未封板“作废） |
| `capacity_mode` | 容量模式02 | 容量组 | **流通市值 ≥ 50亿 ∧ 昨日成交额 ≥ 5亿 ∧ 今日涨幅 ≥ 7%**（**不要求今日有板**）（2026-09 重新定义） |
| `user_strategy` | 用户策略 | 用户策略组 | **无池规则（固定来源）**：monitor 拉取名单后写入 `user_strategy_snapshot`（待接口），看板只读该表；单表整行展示，表为空也常显 |

**展示门槛（2026-10-19，2026-11-11 增补首板竞价分档）**：看板读侧（`board/_snapshot_common.build_rows`）只放行
`seal_prob >= BOARD_MIN_SEAL_PROB`（默认 `0.75`，即 75%）的标的；无 `seal_prob`（尚未出分）也不展示。

**竞价表分档门槛（首板竞价01 / 连板竞价05）**：按首次入池时间 `time` 分档——
`09:15:00–09:19:59` 使用 `BOARD_AUCTION_EARLY_MIN_SEAL_PROB`（默认 `0.82`），
`>=09:20:00` 使用 `BOARD_AUCTION_LATE_MIN_SEAL_PROB`（默认 `0.70`）。
早盘虚拟撮合噪音更大，故门槛更高；09:20 后放宽。作用于
`first_board_auction_snapshot` 与 `consecutive_auction_snapshot`。
旧变量名 `BOARD_FIRST_AUCTION_EARLY_MIN_SEAL_PROB` / `BOARD_FIRST_AUCTION_LATE_MIN_SEAL_PROB` 仍兼容。

**盘中表门槛（2026-12-01 统一为 0.86，2026-12-04 下调为 0.8，2026-12-07 调为 0.837383）**：`first_board_intraday_snapshot` / `consecutive_intraday_snapshot`
新进看板要求 `seal_prob >= BOARD_INTRADAY_MIN_SEAL_PROB`（代码默认 `0.8`；当前 `.env.dev` = `0.837383`）；latch 仍只拦新进，
已展示行跌破 `0.837383` 由前端「隐藏跌破行」（默认勾选）过滤。

**盘中表「分数驱动」入池（2026-12-01）**：除触板通道外，距涨停价 `<= BOARD_INTRADAY_ADMIT_LIMIT_DISTANCE`
（默认 `0.03`，以涨停价为基准，即 `price >= 涨停价 × 0.97`）**且**
`seal_prob >= BOARD_INTRADAY_ADMIT_SEAL_PROB`（代码默认 `0.8`；当前 `.env.dev` = `0.837383`）的标的也入池；
入池后只增不删。Runner 池外候选集（`runner/multi.py::admit_candidates`）与该判据同口径，
否则距涨停 3% 的票永远拿不到 `seal_prob`。

**盘中表入池窗口晚 1 分钟（2026-12-10）**：两张盘中表的入池窗口从 `tick_time >= 09:30`
调整为 **`tick_time >= 09:31`**（`_snapshot_common.INTRADAY_START_NS`）。09:30:00 那一拍是开盘竞价
撮合价的尾巴，不是连续竞价成交，把它当盘中 tick 会让「开盘即涨停」的票从触板通道绕开排除规则；
竞价表（首板竞价01 / 连板竞价05）的 `>=09:30` 名单冻结口径不变。

**盘中表排除「竞价涨停 + 开盘即涨停」（2026-12-02）**：一字板 / 开盘封板的涨停在集合竞价
阶段就已形成，不是盘中形成的板（打板本无介入机会），**两张盘中表都不入池**。判据（严格版）
取同一行 09:25 竞价快照（`immutable.db.auction_limit`）：

- 竞价涨停：`bid_p >= upper_limit`（09:25 盘口有买单封在涨停价）；
- 开盘涨停：`open_price >= upper_limit`（`open_price` = 09:25 撮合价 = 当日开盘价）。

两条**同时**成立才排除。**竞价封住但开盘低于涨停、盘中才涨停的票照常入池**（那才是盘中机会）。
判据只读 09:25 定稿快照，不受盘中炸板/回封影响；数据缺失（无行 / `open_price` NULL）时**不排除**
（fail-open）。实现：`board/sources.py::load_auction_open_limit`，拦截点在
`_snapshot_common.write_intraday_snapshot`（触板与分数驱动两条通道都拦，已入表的行不删），
开关 `BOARD_INTRADAY_EXCLUDE_AUCTION_OPEN_LIMIT`（默认开）。因拦截在写侧，读侧展示、
`runner` 打分池（`BOARD_POOL_TABLES`）、`prev_pool`（昨日池今日）、日终 `load_pool_for_date`
自动同口径。

**竞价表 09:30 冻结（2026-11-11）**：首板竞价01 / 连板竞价05 在 09:30 后**冻结展示成员**。
快照表本身 `>=09:30` 已不再新增行；冻结进一步锁定“09:30 当时可见的 row_id 集合”，
之后即使 `seal_prob` 升高或下降，也不再增减成员。冻结结果写入
`auction_freeze_meta(trade_date, table_name, frozen_at, row_count)` +
`auction_frozen(trade_date, table_name, ts_code, frozen_at)`；空列表也会写 meta（表示已冻结且为空）。
冻结触发点是 `quote/signal_ingest.py` 在 09:30 后首次快照更新完成后调用
`freeze_auction_tables()`；冻结后读侧跳过门槛/latch，只展示冻结成员。
`tipping_mode`（翘板模式04）豁免——其池规则与封板概率门槛天然冲突。
`user_strategy`（用户策略）也豁免——固定来源、表里有什么就展示什么（写入链路待接口），无展示门槛。
过滤只作用于展示层，`*_snapshot` 表保留全量数据（写入/历史回放不受影响）。

**门槛只拦新进，不删已展示（latch，2026-10-19）**：某 `(表, ts_code)` 一旦进过看板，
后续即使 `seal_prob` 跌破门槛或变为缺失，**仍然留在看板**（已展示的数据不能消失）；
读数照实刷新（不冻结旧值），`seal_prob` 仍是当前值。记档按交易日隔离，落盘到
`<immutable 库目录>/board_admitted_<date>.json`（可用 `BOARD_ADMITTED_PATH` 覆盖，
`{date}` 占位），进程重启后仍然生效。灰度开关 `BOARD_SEAL_PROB_LATCH=0` 可退回旧行为
（跌破即隐藏）。

**跌破标记 + 「隐藏跌破行」（2026-11-06，2026-12-01 调整，2026-12-04 门槛改 0.8，2026-12-07 改 0.837383）**：已展示的行若当前 `seal_prob < 0.837383`
（`frontend/components/board/BoardTable.tsx::FALLEN_SEAL_PROB`），数据仍在库；
前端工具栏「隐藏跌破行」默认勾选（`board/page.tsx::hideFallen=true`），**仅前端过滤**这些行（库不删），
表头「N 只」按实际可见行数计（扣除被过滤行）。取消勾选可临时查看（跌破行底色 `#F5E6B8`）；回到 `>= 0.837383` 即恢复无标记。
`seal_prob` 缺失不标记。适用于 6 张表（含豁免门槛的翘板/用户策略——有值才判定）。
原「隐藏空表」（隐藏 0 候选表）逻辑已移除。

**用户策略表（`user_strategy_snapshot`，固定来源）**：列结构与其余 6 张快照表一致。
**写入链路待外部接口**（本期只建表 + 读链路，可用本节末尾的测试 SQL 手工插数）：

- **来源**：monitor 定时拉取外部接口的当日名单（URL / 间隔待接口定型）；
- **替换语义**：一次成功拉取 = 单事务「`DELETE trade_date=?` 全部 + `INSERT` 新名单」，
  掉出名单的票当帧消失；HTTP 2xx + 合法空数组视为**权威空名单**（清空分区，分区仍常显），
  超时 / 非 2xx / 解析失败视为拉取失败——**表保持上一份名单不变**；
- **字段**：`time` 统一 `09:15:00`；`price / pct_chg / amount` 由服务按 0.5s shm 批次更新；
  成员当前无行情时先插 NULL 行，后续 tick 补齐；`auction_pct / auction_amount` **不写表**，
  读侧从 `auction_limit` 补（与盘中 4 表同口径）；
- **回放**：回放切换**不清空**该表（非 shm/回放产物），但回放模式**禁用拉取**，
  避免用 live 名单写回放日期；因此回放历史日该分区通常为空；
- **打分**：该表标的**参与打分**（`score.repository.BOARD_TABLES` 与
  `scoring.multi_contracts.BOARD_POOL_TABLES` 均已包含）。注意 `load_pool` 取池表
  `MAX(trade_date)`，测试数据的 `trade_date` 必须是目标交易日，否则会影响打分池日期；
- **排名副作用**：进入 `BOARD_POOL_TABLES` 后，这些票同时进入模型 rank 的截面宇宙，
  官方 rank 会随用户策略名单变化（2026-10 决策，已接受）。

测试数据（`trade_date` 必须与看板/打分目标交易日一致；示例用 `20260915`）：

```sql
INSERT INTO user_strategy_snapshot
  (trade_date, ts_code, time, pct_chg, amount, price)
VALUES ('20260915', '600001.SH', '09:15:00', 3.2, 150000000, 10.50)
ON CONFLICT(trade_date, ts_code) DO UPDATE SET
  time = excluded.time,
  pct_chg = excluded.pct_chg,
  amount = excluded.amount,
  price = excluded.price;

-- 清理测试数据
DELETE FROM user_strategy_snapshot WHERE trade_date = '20260915';
```

**关注集合**（上述规则的输入范围，`board/sources.collect` 产出）＝
昨日涨停 ∪ 09:25 竞价快照 ∪ 封板状态（`stock_status`）∪ 有策略打分的标的 ∪
全市场快照中已触板/已封板的标的。容量模式与翘板模式也在此集合内筛选——
即「容量达标 ∩ 当日有异动」，与业务确认前不放全市场大市值股进表。

**已知覆盖缺口（触板未封板）**：`stock_status` 只包含**产生过封板/炸板/回封事件**的标的
（聚合层 `SealSignal` 只在状态边沿 emit），`first_touch_time` 也只在事件里带出。因此
"曾触板但从未封板"的标的：`is_touched` 仍成立（由快照价 ≥ 涨停价推出），但**时间列为 null**
——`翘板模式04`（触板 ∧ 未封板）几乎整表如此；历史日期连快照都没有，这类标的可能整只取不到。
修复方案见 §5。

**待业务确认**：（已清）`翘板模式04` 与 `容量模式02` 均已于 2026-09 重新定义，见 §6.10 / §6.11。

**`daily_limit.trade_date` 语义（写入端）**：键是**该盘前数据所服务的交易日**（即看板 `?date=` 的取值），
不是涨停发生日——09/16 盘前加载的"昨日涨停"按 `trade_date='20260916'` 落库。
写入点有两处：实盘启动（`main.lifespan`，键取 `trade_cal` 的最近交易日）与
回放加载上下文（`market/context.load_for_trade_date`，键取回放日期）。

**默认交易日（读取端）**：看板 SSE 不带日期时取 `sources.panels_trade_date()`
= **日历今日**（Asia/Shanghai）。只看当日数据：盘前、非交易日、或当日链路尚未产出时，
各表一律为空（**不回落到上一交易日**，否则会把昨日行情当成今日展示）；要看历史日期必须显式传 `?date=YYYYMMDD`。
> 2026-09-30 产品决定，取代旧规则（取 `immutable.db` 三张按日表 `MAX(trade_date) <= 今日` 的最大值）。

---

### 3.1 表级「昨日池今日」（`tables[].prev_pool`）

- **池子**：D-1 的 6 张 `*_snapshot` 表（`first_board_auction` / `first_board_intraday` /
  `consecutive_auction` / `consecutive_intraday` / `tipping_mode` / `capacity_mode`）的**全量** `ts_code`；
  不套用 D-1 的展示门槛/latch/冻结集，也不含 `user_strategy`。
- **收益**：`(D 最新价 − D-1 收盘价) / D-1 收盘价`。
  - live / 回放：`tick.price / tick.pre_close`（`pre_close` 即 D-1 收盘，交易所口径）；
  - 其它历史日：读 D-1 行上的 3 列。
- **存储（不建新表）**：6 张表各 3 列，写在 **D-1 行**：
  - `"close"`：D-1 收盘价；live 从 09:15 首个 tick 写一次（`COALESCE` 不覆盖）；
  - `next_day_price`：D 最新价；live 从 **09:25** 起每分钟写；
  - `next_day_updated_at`：该价格时间（`YYYY-MM-DD HH:MM:SS`）。
- **展示**：09:25 起；每张表表头 `昨日池今日 +1.83%`（2 位小数、涨红跌绿、无数据 `-`）；
  停牌/无 tick 剔除，不做有效数展示。
- **历史**：只读落库值，不走 tick 口径。
- **回放**：与 live 同口径——`tick_cache` 的时间就是回放时钟，`close` 从 09:15、
  `next_day_price` 从 **09:25** 起按分钟写到 **D-1 行**，因此**被回放过的历史日会被补齐**；
  回放中显示的是**回放时点值**（放完即当日最终值，提前中断则停在中断时点），09:25 前仍显示 `-`；
  回放日切换时清空池子/落库节流缓存，避免把上一天的价格写进错误的表。
  `source` 仍返回 `live`（tick 口径）。
- **回退**：某表 D-1 行**没有任何** `next_day_price` 时：
  1. 先用 Tushare `daily(D)` 的 `pre_close`/`close`（`source="daily"`，与 live 的 `pre_close` 同口径，
     一次请求覆盖全市场；开关 `PREV_POOL_DAILY_FALLBACK`，默认开）；
  2. `daily` 不可用（如当天未发布/网络失败）时，再按 `kline_bar` 两日最后一根 1min bar 的
     `close` 现算（`source="kline"`，不复权口径；开关 `PREV_POOL_KL_FALLBACK`，默认开；
     kline 只覆盖 20260909 起）。
- **部分库存**：库存值覆盖率 `n_valid / n_pool` ≥ `MIN_STORED_COVERAGE`（默认 `0.8`）时只用库存值、
  缺行剔除、不混 kline 口径；低于阈值视为残缺样本（如 live 只吃到尾部 tick 时写出的 12/88），
  整表交给 kline 回退。
- **会话日无样本**：live/回放当下 tick 口径算不出样本（当天启动较晚、盘后重启、回放未到 09:25）时，
  回落已落库值 → kline，不直接把表头显示成 `-`；09:25 前仍显示 `-`。
- **live 跨日**：`prev_pool` 检测到 live 日期变化时重置 `tick_cache` 并返回 `-`；
  live 数据源仍按启动日固定，**live 服务需按运维约定每日重启**（跨日热切换不在本需求内）。
- **失败**：落库 best-effort（WARNING，不重试、不阻塞帧）；指标计算失败只让该表 `prev_pool=null`。

## 4. 首板竞价快照（`first_board_auction_snapshot`）

> **已废止，被 §6 取代。** 本章保留为设计演进记录：2026-09 决策改为「shm 行情快照 →
> 表 → 端点只读表」，且表列按前端展示的 tick 派生字段重建（不再有 `bid_p/bid_v/upper_limit/pre_close`）。
> 实现见 `service/app/board/first_board_auction.py`。

### 4.1 为什么必须落库

聚合层快照段（`MarketSnapshotStore`）的槽是**原地覆盖**的"当前值"，不是事件日志：

- Rust `snapshot_store.rs::update_tick()` 每条 tick 往**同一槽的同一批偏移**写（plain store），
  没有历史、没有版本；
- 一次 `read_snapshots()` 得到的是"**此刻**的全市场状态"，每票的时点由槽内 `tick_time_ns` 决定；
- 过了 09:30 连续竞价开始，槽里 09:25 的竞价状态**被覆盖且永久消失**；
- 历史 `?date=` 更无从谈起（shm 里装的永远是今天）。

所以"09:25 竞价值"必须**在那一刻抓下来自己存**——这就是本表的唯一理由。

### 4.2 数据来源

| 项 | 值 |
|---|---|
| shm 段 | `/dev/shm/qsg_aggregation_snapshot`（`MARKET_SNAPSHOT_SEGMENT`），每票 256B 槽 |
| 读取器 | `service/app/persistence/snapshot_reader.py::MarketSnapshotReader` |
| 需要的字段 | `bid_p1`(48) / `bid_v1`(56) / `upper_limit`(32) / `pre_close`(40) / `amount`(170) / `price`(16) / `tick_time_ns`(130) |
| 时点判定 | META `market_time()`（offset 0，单次 8 字节读）；**不用墙钟** |

### 4.3 采集与锁存

挂在现有 `quote/signal_ingest.py::_poll_loop`（0.5s）上，**不新建触发链路**：

```
每 0.5s：
  读 META market_time()
    ├─ ∈ [09:25:00, 09:30:00) 且本交易日未锁存
    │     → read_snapshots() 全量读一次 → 锁存（首条优先，之后不覆盖）
    └─ ≥ 09:30:00 且已锁存
          → flush 落库（每交易日一次）
```

要点：

- **判定用数据时间**（`market_time`，源自 Rust `update_tick` 里的 `market_time_ns().store(tick.data_time)`），
  live 与 replay 走同一条判定，`--speed N` 不受影响；
- **窗口 `[09:25:00, 09:30:00)`** 不是随意取的 5 分钟：这是"A 股竞价已撮合、连续竞价未开始"的静默期，
  槽里仍持有 09:25 的值且不会被覆盖；
- **首条优先**：与 shm 的"最新覆盖"语义**相反**——快照要的是冻结；
- **不在窗口内做全量扫描**：`read_snapshots()` 是 6000 槽 × ~21 次 `struct.unpack_from`，
  用 META 的 8 字节读先把扫描压到"窗口内的那几次"；
- **交易日切换清空锁存**，避免回放连续两日时同一 `ts_code` 沿用上一日的值。

**已知限制**：服务必须在窗口内运行，否则当天补不回来（槽里已是盘中值）。

### 4.4 表结构

```sql
CREATE TABLE IF NOT EXISTS first_board_auction_snapshot (
    trade_date  TEXT,
    ts_code     TEXT,
    time        TEXT,      -- HH:MM:SS，窗口内首条有效竞价 tick
    bid_p       REAL,      -- bid_p1：入池判据 + 竞价价
    bid_v       INTEGER,   -- bid_v1：只存不判
    upper_limit REAL,
    pre_close   REAL,
    pct_chg     REAL,      -- 撮合价（缺失回退 bid_p1）vs 昨收，百分数
    amount      REAL,      -- acc_turnover，元
    price       REAL,      -- 撮合价：竞价窗口内「最新价」列的降级源（§4.9）
    PRIMARY KEY (trade_date, ts_code)
)
```

写入规则：

| 规则 | 说明 |
|---|---|
| 只写有效行 | `bid_p` / `upper_limit` / `pre_close` 任一非正则**跳过并继续等窗口内下一条**，不锁存残缺行 |
| 幂等 | `ON CONFLICT(trade_date, ts_code) DO NOTHING`；返回值计**实际**写入行数 |
| 缺失写 NULL | 不用 `0.0` 兜底（§2.1） |
| 不 DROP 旧表 | 见 §4.7 |

### 4.5 读链

| 场景 | 来源 |
|---|---|
| 当日、窗口内未落库 | 内存锁存（`market_state`） |
| 当日、已落库 | `immutable.db.first_board_auction_snapshot` |
| 历史 `?date=` | 同上（表） |

**不降级**：读链到此为止，**不再回落到 `auction_limit`**。shm 读不到 → 竞价列 `null` →
入池判据不成立 → 首板竞价表为空。因此 §4.6 的失败可见是必要条件。

### 4.6 失败可见

"不降级"之后，失败的唯一表现是空表——而空表与"今天确实没有竞价涨停的票"外观一致。
最小实现（不改 API）：0.5s 轮询里在"快照段打不开 / `market_time` 为空 / 过了窗口仍未锁存"
时打 WARN（每天至少一条）；落库当天 0 行也打一条。

### 4.7 前置依赖

| # | 依赖 | 说明 |
|---|---|---|
| **P1** | **shm 权限（硬前提）** | `service` 与 `quote-ingest` 必须**同一用户**运行。当前不同用户且 `/dev/shm/shmem_*` 为 `0600`，读取报 `Permission denied`（`snapshot reader: 打开失败`）。不修则本表恒空 |
| **P2** | **Rust 补 `OFF_AMOUNT` / `OFF_ACC_VOLUME`** | `snapshot_store.rs::update_tick()` 只写到 `OFF_ASK_V2 = 162`，而 Python `snapshot_reader` 已按 170/178 读 → **「竞价金额」恒 0.0**。`Tick.acc_turnover` 在 `convert.rs` 已有值，槽长 256（178+8 < 256）有余量。**跨仓改动，需在 ECS 构建发布，且两侧 ABI 同批** |

### 4.8 非目标

- 不做运行时降级（§4.5）；
- 不把盘中值写入本表（表只冻结竞价时点）；
- 不改 6 表分组与池规则（§3）；
- 不为"首板"在写侧过滤（入池规则仍在 `groups.py` 读侧，避免同一规则两处维护）。

### 4.9 对 §2 契约的变更（待实施）

| # | 列 | 变更 | 同步点 |
|---|---|---|---|
| 1 | 时间 | 竞价表分支的源表：`auction_limit.time` → `first_board_auction_snapshot.time` | `columns.py` store 文案 |
| 11 | 最新价 | 竞价表在竞价窗口内（`shm.price` 不可用）降级用竞价撮合价 `price`；**`6 表相同` → `按表`** | `columns.py` store + `per_table`（新增 `PER_TABLE_PRICE`）；`test_board_columns.py` 的按表集合加 `"price"` |
| 12 | 竞价涨幅 | 源表 → `first_board_auction_snapshot.pct_chg` | `columns.py` store 文案 |
| 13 | 竞价金额 | 源表 → `first_board_auction_snapshot.amount` | `columns.py` store 文案 |

另有两条与源表无关的同步：`groups.build_row` 实现 #11 的降级。
（原还有一条“新表加入 `sources.TRADE_DATE_TABLES`”：2026-09-30 起缺省交易日 = 日历今日，
该常量与表扫描逻辑已删除，新增按日表不再需要登记。）

> **旧表 `auction_limit` 一直保留写，目的 = 留档**：它与本表是同一时点的两套采集链路
> （tick 流 vs shm）。对账时注意旧表**不校验有效性**，会写残缺行，需过滤
> `pre_close > 0 AND upper_limit > 0`。排查时它也可作旁路参照（shm 读不到时旧表可能有数据），
> 但**不作为运行时降级**。

---

## 5. 遗留与待办

| 项 | 说明 |
|---|---|
| 首触时间（跨仓库） | `seal-signal` 在首触边沿额外 emit 一条事件（建议 `event_code = 4.0`），Python 侧只 UPSERT `stock_status.first_touch_time`。**2026-09-22 决策：接受"触板未封板票时间列为空"，本次不实施** |
| 落库端 0.0 兜底 | `persist_signals` 的 `pre_close <= 0` 仍可能下发 `pct_chg = 0.0`，看板会把"不可计算"显示成平盘 |
| `score` / `seal_prob` | 需 M9 打板领域策略库产出，当前 `null` |
| `rows[].hidden` | 无产出方（策略/人工屏蔽未定），前端"隐藏记录"开关无效 |
| 实时刷新 | 未接（轮询/SSE）；端到端按需拉取（§2.2） |
| 组级四价 | `open/high/low` 仍读 `stock_status`（快照槽无该字段） |
| 旧文档归档 | `docs/design/board/board-intraday-shm.md` 待归档（未跟踪，内容已拆入本文件与 `remaining_todos`） |

上述各项的负责人与验收标准见 `docs/remaining_todos_20260916.md`。

---

## 6. 首板组取数端点（`GET /board/first-board-auction` = 竞价01 + 盘中03）

> **已实现，测试守护**（`tests/test_first_board_auction.py`、`tests/test_first_board_intraday.py`）。
> 本节取代 §4；并**废止** `docs/design/board/board-intraday-shm.md` §B 的「不做这张表、锁存留在
> Python `market/auction.py`」决定——现改为 shm 行情快照 → 表 → 端点只读表。
> **决策过程与理由**见六份 grill 记录：`docs/design/board/board-first-board-auction-endpoint.md`（竞价01）、
> `docs/design/board/board-first-board-intraday-endpoint.md`（盘中03）、
> `docs/design/board/board-consecutive-auction-endpoint.md`（连板竞价05）、
> `docs/design/board/board-consecutive-intraday-endpoint.md`（连板盘中06）、
> `docs/design/board/board-tipping-mode-endpoint.md`（翘板模式04）、
> `docs/design/board/board-capacity-mode-endpoint.md`（容量模式02）。

### 6.1 数据流

```
shm 行情快照 (/dev/shm/qsg_aggregation_snapshot, MarketSnapshotReader)   ← 五张 shm 表
   │  0.5s 轮询一次、读一份快照（quote/signal_ingest.py::_poll_loop）
   ├──▶ first_board_auction_snapshot 表（首板竞价01：只增不删 / 09:30 后名单冻结、只更实时列）
   ├──▶ first_board_intraday_snapshot 表（首板盘中03：只增不删）
   ├──▶ consecutive_auction_snapshot 表（连板竞价05：同竞价01，池判据=昨日涨停）
   ├──▶ consecutive_intraday_snapshot 表（连板盘中06：同盘中03，池判据=昨日涨停）
   └──▶ capacity_mode_snapshot 表（容量模式02：只增不删，扫全市场）

Python tick 流 (main.py::_consume_tick，逐 tick)                            ← 翘板模式04
   └──▶ tipping_mode_snapshot 表（今日曾跌停 ∧ 已撬开；shm 无 lower_limit/low，只能走这条）
   ▼
GET /board/first-board-auction/stream    ← 前端 useBoardPanels（EventSource 订阅）
   └─ 单生产者（broadcast.py）每 0.5s 调六个内部 builder，按 table.id 合并
      → { date, groups, columns, model_score_close? }，广播给所有 SSE 连接（内容不变不发帧）
```

端点**只读表**；历史日期也只读表。旧 `GET /board/panels` 已删除（看板只走 SSE）。
**不暴露**单独的 `/board/first-board-intraday` 路由。

### 6.2 表结构（列 = 前端展示的 tick 派生字段）

```sql
CREATE TABLE IF NOT EXISTS first_board_auction_snapshot (
    trade_date     TEXT,
    ts_code        TEXT,
    time           TEXT,   -- #1  时间     实时
    pct_chg        REAL,   -- #6  涨幅     实时
    amount         REAL,   -- #9  金额     实时
    price          REAL,   -- #11 最新价   实时
    auction_pct    REAL,   -- #12 竞价涨幅 冻结(09:30)
    auction_amount REAL,   -- #13 竞价金额 冻结(09:30)
    PRIMARY KEY (trade_date, ts_code)
);
CREATE TABLE IF NOT EXISTS first_board_intraday_snapshot (
    trade_date     TEXT,
    ts_code        TEXT,
    time           TEXT,   -- #1  时间     实时
    pct_chg        REAL,   -- #6  涨幅     实时
    amount         REAL,   -- #9  金额     实时
    price          REAL,   -- #11 最新价   实时
    auction_pct    REAL,   -- #12 预留列，当前不填（恒 null）
    auction_amount REAL,   -- #13 预留列，当前不填（恒 null）
    PRIMARY KEY (trade_date, ts_code)
);
CREATE TABLE IF NOT EXISTS consecutive_auction_snapshot (
    trade_date     TEXT,
    ts_code        TEXT,
    time           TEXT,   -- #1  时间     实时
    pct_chg        REAL,   -- #6  涨幅     实时
    amount         REAL,   -- #9  金额     实时
    price          REAL,   -- #11 最新价   实时
    auction_pct    REAL,   -- #12 竞价涨幅 冻结(09:30)
    auction_amount REAL,   -- #13 竞价金额 冻结(09:30)
    PRIMARY KEY (trade_date, ts_code)
);
CREATE TABLE IF NOT EXISTS consecutive_intraday_snapshot (
    trade_date     TEXT,
    ts_code        TEXT,
    time           TEXT,   -- #1  时间     实时
    pct_chg        REAL,   -- #6  涨幅     实时
    amount         REAL,   -- #9  金额     实时
    price          REAL,   -- #11 最新价   实时
    auction_pct    REAL,   -- #12 预留列，当前不填（恒 null）
    auction_amount REAL,   -- #13 预留列，当前不填（恒 null）
    PRIMARY KEY (trade_date, ts_code)
);
CREATE TABLE IF NOT EXISTS tipping_mode_snapshot (
    trade_date     TEXT,
    ts_code        TEXT,
    time           TEXT,   -- #1  时间     实时
    pct_chg        REAL,   -- #6  涨幅     实时
    amount         REAL,   -- #9  金额     实时（真值：tick.acc_turover）
    price          REAL,   -- #11 最新价   实时
    auction_pct    REAL,   -- #12 预留列，当前不填（恒 null）
    auction_amount REAL,   -- #13 预留列，当前不填（恒 null）
    PRIMARY KEY (trade_date, ts_code)
);
CREATE TABLE IF NOT EXISTS capacity_mode_snapshot (
    trade_date     TEXT,
    ts_code        TEXT,
    time           TEXT,   -- #1  时间     实时
    pct_chg        REAL,   -- #6  涨幅     实时
    amount         REAL,   -- #9  金额     实时（shm amount(170)，当前 0.0）
    price          REAL,   -- #11 最新价   实时
    auction_pct    REAL,   -- #12 预留列，当前不填（恒 null）
    auction_amount REAL,   -- #13 预留列，当前不填（恒 null）
    PRIMARY KEY (trade_date, ts_code)
);
```

### 6.3 写入规则

| 规则 | 说明 |
|---|---|
| 入池判据 | 昨日未涨停（`stock_last_limit.is_limit_up == 0`）∧ **`[09:15, 09:30)` 内有效价触到一次 ≥ 涨停价**；有效价：`<09:25` 用虚拟撮合价 `bid_p1`，`[09:25, 09:30)` 用撮合价 `price`（缺失回落 `bid_p1`）。**只在写入端判定，判定输入不入表** |
| 只增不删 | 触到一次即**永久留表**（`[09:15,09:25)` 不再“跌出即删”、`[09:25,09:30)` 不再“撮合未在涨停即删”）；未满足判据时已入表行不删除，继续更新实时列 |
| `#1 时间` | **冻结在首次入池**那一刻（起算点 09:15:00）；后续任何 UPSERT/UPDATE 都不改 `time` |
| `09:15–09:25` | 金额/竞价金额取**虚拟撮合金额** `bid_p1 × bid_v1`（尚未撮合，累计成交额恒 0）；`bid_v1` 缺失写 NULL |
| `09:25–09:30` | 仍可新增（用撮合价判定）；对**所有已入表行**把冻结列 `auction_pct/auction_amount` 更新为**09:25 撮合价 / 真实累计成交额**（即使其 09:25 有效价 < 涨停也照写） |
| `tick_time >= 09:30` | **名单冻结（不再新增行）**：只 `UPDATE` 已入表行的实时列 `pct_chg/amount/price`；**不动 `time` 与冻结列** |
| 缺失语义 | `price <= 0` → `pct_chg/auction_pct` 为 `NULL`（不编造 `-100%`） |
| 历史 | 只读表 |

**连板竞价05（`consecutive_auction.py`）**：与上表**完全同规则**，仅入池判据改为
**昨日涨停（`is_limit_up == 1`）∧ `[09:15, 09:30)` 内有效价触到一次 ≥ 涨停价**（列/窗口/只增不删/冻结/历史全同）。

**首板盘中03 写入规则（只增不删，`first_board_intraday.py`）**：

| 规则 | 说明 |
|---|---|
| 窗口 | **仅 `tick_time >= 09:31`**（`INTRADAY_START_NS`）才读写；`<09:31`（含 `tick_ns <= 0` 与 09:30 竞价撮合尾巴）一个字节都不动 |
| 入池判据 | 昨日未涨停（`is_limit_up == 0`）∧ `price > 0` ∧ `upper_limit > 0` ∧ `price >= upper_limit` |
| 排除（新进） | 名称中带 ST（写侧兜底 `st_by_name`）∧ 竞价涨停∧开盘即涨停（`auction_open_limit`）都不入池；已入表行不删 |
| 满足 | UPSERT（`time` 仅首次写入）`pct_chg/amount/price`（预留列不动） |
| `#1 时间` | **冻结在首次入池**；后续只更新 `pct_chg/amount/price` |
| 不满足 | 已入表行**不删除**（`price<=0` 时不动），继续更新实时列 → 表 = “今日曾涨停” |
| 无 shm 槽的票 | **不主动删**（避免误删） |
| 历史 | 只读表 → 留下“当天曾触板”的名单 |

**连板盘中06（`consecutive_intraday.py`）**：与上表**完全同规则**，仅入池判据改为
**昨日涨停（`is_limit_up == 1`）**（列/窗口/只增不删/历史全同）。

**翘板模式04 写入规则（只增不删，`tipping_mode.py`，挂 `_consume_tick` 逐 tick）**：

| 规则 | 说明 |
|---|---|
| 数据源 | **Python tick 流**（`main.py::_consume_tick`，逐 tick）——shm 无 `lower_limit`/`low` |
| 入池判据 | **今日曾跌停（`tick.low <= tick.lower_limit`）∧ 已撬开（`tick.price > tick.lower_limit`）** |
| 满足 | UPSERT（`time` 仅首次写入）`pct_chg/amount/price`（`#9`= `tick.acc_turover`，**真值**） |
| `#1 时间` | **冻结在首次入池**；后续只更新 `pct_chg/amount/price` |
| 不满足 | 已入表行**不删除**，继续更新实时列（`price<=0` 时不动） |
| 历史 | 只读表 |

**容量模式02 写入规则（只增不删，`capacity_mode.py`，挂 `_poll_loop`）**：

| 规则 | 说明 |
|---|---|
| 数据源 | shm 全市场快照（最新价/涨幅）＋ HistCache（流通市值/昨日成交额） |
| 候选范围 | **扫全市场**（不要求有板；+7% 的票可能不在原关注集合内） |
| 入池判据 | **流通市值 ≥ 50亿 ∧ 昨日成交额 ≥ 5亿 ∧ 今日涨幅 ≥ 7%** |
| 单位 | 流通市值/昨日成交额均换算为**元**；昨日成交额 = `StockHist.prev_amount`（**千元**×1e3，按 `limit_date` 精确取） |
| 满足 | UPSERT（`time` 仅首次写入）`pct_chg/amount/price` |
| `#1 时间` | **冻结在首次入池**；后续只更新 `pct_chg/amount/price` |
| 不满足 | 已入表行**不删除**，继续更新实时列 |

### 6.4 13 列（新端点口径）

| # | 列 | 字段 | 新端点来源 | 时点 |
|---|---|---|---|---|
| 1 | 时间 | `time` | 表 `time` = 首次入池时写入的 shm 槽 `tick_time_ns(130)`（之后冻结） | 首次入池 |
| 2 | 概念 | `topics` | 题材引擎 → 手工补录 `manual_topics.csv`（覆盖 events）→ 降级 `events.db.layer`（占位符按 NULL）→ 同花顺概念兜底 | 非 tick |
| 3 | 异动原因 | `reason` | `stock_basic.lu_desc`（启动落库）→ 降级 `events.db.reason` | 非 tick |
| 4 | 代码 | `code` | ts_code → 6 位 | — |
| 5 | 名称 | `name` | `stock_basic` → `market_state` | 非 tick |
| 6 | 涨幅 | `pct_chg` | 表 `pct_chg` = `(price − pre_close)/pre_close` | 实时 |
| 7 | 得分 | `score` | 策略任务（本期无产出 → `null`） | — |
| 8 | 封板概率 | `seal_prob` | 策略任务（本期无产出 → `null`） | — |
| 9 | 金额 | `amount` | 表 `amount` = shm `amount(170)` | 实时（**当前 `0.0`，见 §6.6**） |
| 10 | 流值 | `float_mv` | `daily_basic.circ_mv` | 非 tick |
| 11 | 最新价 | `price` | 表 `price`：**首板组两张表**按 `/market` 口径对齐（见 §6.12）；其余表 = shm `price(16)` 原始 `last_price` | 实时 |
| 12 | 竞价涨幅 | `auction_pct` | 竞价类表：表自己的列（`<09:30` 实时行情冻结）；其余表：`auction_limit.pct_chg`（§6.12） | 竞价类=冻结 / 其余=09:25 快照 |
| 13 | 竞价金额 | `auction_amount` | 竞价类表：表自己的列（`<09:30` 实时行情冻结）；其余表：`auction_limit.amount`（§6.12） | 竞价类=冻结 / 其余=09:25 快照 |

非 tick 字段在读取时从各自权威来源拼，不进本表。
（`columns.py` 描述逐列口径；端点逐列映射以本节为准。）

**排序口径**：`time / code / name / price / pct_chg / auction_pct / auction_amount / amount / float_mv / topics`
及模型列可排序（`content` 不可）。数值列按数值比较；`code/name/topics` 按 `zh-Hans-CN`
拼音（ICU Collator，数字串按数值，故 6 位代码按数值序）比较，`topics` 取展示用的首个题材；空值（`null`/空串）
无论升降序**恒排最后**。

### 6.5 响应信封

新端点返回 **`{ date, groups }`**，**不含 `market_time/session`**（2026-09 决策）；
`groups[首板组/连板组/容量组/资讯组]`，6 张策略表结构齐全，**六张表均可有 `rows`**
（`first_board_auction` / `first_board_intraday` / `consecutive_auction` / `consecutive_intraday` /
`tipping_mode` / `capacity_mode`）；资讯组 `rows=[]`；
组级 `metrics` 四项按 §2.2 计算（`sources.group_metrics` 同一实现，merge 后重算）；
`emotion/position` 恒 `null`、`status=监控中`。

（已删除的旧 `/board/panels` 曾返回 `market_time/session`；SSE 响应不含。）

**日终终值块（顶层 `model_score_close`，可选）**：盘后 `close` 链路写入 `model_score_close`
之后，帧顶层附带该交易日的终值表整块：

```
model_score_close: {
  rows, trade_date, task_id, updated_at,
  outputs: [{ key, model_id, output_name, label, format, display_order }],
  data:    [{ ts_code, name, values: { "limit_up_v1.score": 82.5 } }]
}
```

- **没有行时不带该键**（帧与本次改动前逐字节一致）；前端据此隐藏顶栏「日终终值」入口。
- 该块是**表数据本身**：不过滤 `enabled`、不做准入门槛，与 `rows[].model_values`
  的 D26 口径（只含 enabled 列且有输出）**不同**，不要混用于展示判定。
- `outputs[].label/format` 复用 `board_model_column`；表里出现但未配置的输出以
  `column_key` 兜底（`format=null` → 前端按 `float:2`）。
- `task_id` 形如 `close_YYYYMMDD`；`updated_at` 为落库时间（主跑，失败重试
  覆盖后取最新），用于区分两次写入。
- 读取走 `sources.load_model_close_block`（`_read_cached`，TTL 30s）：close 表一天
  只变 1 次，不让 2Hz 的帧跟着多查库。

### 6.6 已知限制 / 部署前提

- **P2（已修，待跨仓提交）**：Rust `snapshot_store.rs::update_tick()` 已补写 `OFF_AMOUNT(170)`/
  `OFF_ACC_VOLUME(178)`（本地已构建二进制，未 commit）；本侧读取本就按 170/178，故 #9/#13 在
  09:25 撮合后即有值（撮合前 `amount` 真值为 0）。
- **P1（硬前提）**：`service` 与 `quote-ingest` 必须同一用户运行，否则 shm 读不到、新表恒空。
- 竞价表须在 `<09:30` 窗口内运行、盘中表须在盘中运行，否则当天补不回来。

### 6.7 首板盘中03（`first_board_intraday`）取值

`#6/#9/#11` 实时同竞价表；`#1` = 实时 tick 时间；`#12/#13` = 表预留列（当前恒 `null`）；
非 tick 列读取时从原来源拼。**无冻结列**；成员资格 = **当日曾** `price >= 涨停价`（只增不删）。

### 6.8 连板竞价05（`consecutive_auction`）

与「首板竞价01」**完全对称**：同一套 13 列取值与写入窗口（`09:30` 后名单冻结、冻结列不再变，
`>=09:30` 只更已入表行的实时列），**唯一差别是入池判据 `is_limit_up == 1`（昨日涨停/打板）**。
本期不增连板专属列（一进二/二进三等）。表 `consecutive_auction_snapshot`，写入端
`write_auction_snapshot(..., lambda times: times >= 1)`（见 `_snapshot_common.py`）。

### 6.9 连板盘中06（`consecutive_intraday`）

与「首板盘中03」**完全对称**（只增不删、无冻结列、`>=09:31` 且 `price >= 涨停价` 入池、
炸板不删），**唯一差别是入池判据 `is_limit_up == 1`（昨日涨停）**。表 `consecutive_intraday_snapshot`,
写入端 `write_intraday_snapshot(..., lambda times: times >= 1)`。

### 6.12 首板组 `#11 最新价` 对齐 `/market` + 竞价 3 列来源

**`#11 最新价`（仅首板组 `first_board_auction` / `first_board_intraday`）**：写入端存 `price` 前按
`/market` 口径换算——**竞价窗口（`09:15–09:30`、`14:57–15:00`）内用 `bid_p1`（无则 `price`），
其余用 `price`（无则 `bid_p1`）；`≤0 → NULL`**（非正价格按缺失）。其余 4 张表不做此对齐（`#11` = 原始 `last_price`）。
实现：`_snapshot_common.market_aligned_price()`，两张首板组表的 `write_*(..., align_price=True)`。

**`#12 竞价涨幅` / `#13 竞价金额` 来源按表区分**（不是兑底）：
- **竞价类**（`first_board_auction` / `consecutive_auction`，`own_auction=True`）：用**表自己的列**
  （写入端在 `<09:30` 从**实时行情/shmm** 冻结），**不关 `auction_limit`**；
- **其余 4 张**（盘中×2 / 翘板 / 容量）：取**全市场 09:25 竞价快照 `auction_limit`**（`pct_chg` / `amount`）。

### 6.10 翘板模式04（`tipping_mode`）

**重新定义**（2026-09）：**今日曾跌停（`low <= lower_limit`）∧ 已撬开（最新价 > 跌停价）**；
旧口径”涨停触板未封板“作废。**数据源是 Python tick 流、不是 shm**——因为 shm 槽没有 `lower_limit`/`low`；
写入端挂在 `main.py::_consume_tick`（逐 tick），`#9 金额` 取 `tick.acc_turover`（**真值**，不受 P2 影响），
`#6=(price−pre_close)/pre_close`、`#11=tick.price`、`#1=tick.time`；只增不删（曾跌停且撬开即留表），无冻结列，`#12/#13` 预留 `null`。
表 `tipping_mode_snapshot`。

### 6.11 容量模式02（`capacity_mode`）

**重新定义**（2026-09）：**流通市值 ≥ 50亿 ∧ 昨日成交额 ≥ 5亿 ∧ 今日涨幅 ≥ 7%**（**不要求今日有板**）。
旧口径（`流通市值 OR 成交额`、可选有板）作废。**数据源仍是 shm 全市场快照**（最新价/涨幅）＋ HistCache：
流通市值 `circ_mv`、**昨日成交额** `StockHist.prev_amount`——后者是 2026-09 新增字段，在 `HistCache` 构建时
按 `limit_date`（昨交易日）从 `daily.amount`（**千元**，×1e3 换算为元）精确取（见 §6.2 注释与 `sector/hist_cache.py`）。
写入端挂 `_poll_loop`（0.5s），**扫全市场**（不要求有板）筛三条件；只增不删（曾满足即留表），无冻结列。
`#12/#13` 读取时取 `auction_limit`（见 §6.12）。表 `capacity_mode_snapshot`。

### 6.13 头部「仓位」徽标（`GET /board/position-advice`）

看板页面头部（`frontend/app/board/page.tsx`）展示外部 `market-timing-with-ai` 的**择时方案仓位**：

- 上游：`GET {MARKET_TIMING_BASE_URL}/market/scheme-positions?trade_date=YYYY-MM-DD&user_schemes_limit=N`
  （公开只读、无 token；`trade_date` 兼容 `YYYYMMDD`，转发前转横线格式）；
- 返回结构（上游）：
  - `builtin`：4 个内置方案（`balanced/technical/ma_system/conservative`）各自的逐指数仓位；
  - `user_schemes`：**跨用户**按 `updated_at` 倒序（同时间按 `scheme_id`）的用户方案，最多 `user_schemes_limit` 条；
  - `user_schemes_total`：用户方案总数（用于「更多…（共 N 个）」）；
  - 每项含 `positions`（`{ts_code: 0~1}`）与 `avg_position`；`trade_date` 为解析后的 as-of 日。
- 看板口径：
  - **常驻 4 个内置方案**（短名：均衡/技术/均线/保守，固定顺序）+ **1 个 `updated_at` 最新的用户方案**；
  - 其余用户方案进下拉；**用户方案总展示上限 10 个**（1 常驻 + 9 下拉），超出时下拉底部显示
    `更多…（共 N 个）`（纯标签、不可点）；
  - 每方案 `position_pct = round(6 个指数仓位均值 × 100)`；无数据显示 `-`；
  - 用户方案名超过 10 个字截断为「前 10 字 + …」，全名放 tooltip；
  - tooltip 同时给出：全名、`risk_profile`、`as_of`（= 上游 `trade_date`）、`updated_at`（转北京时间）、
    逐指数明细；上游失败回显旧值时标注「缓存」。
- 失败不阻断看板：首次失败返回 200 + 空 `builtin` + `error`（前端隐藏整块仓位区）；
  有旧值时 `stale=true` 回显；结果缓存 `MARKET_TIMING_CACHE_S`（默认 60s，失败 15s）。端点**不鉴权**（同 SSE）。
- 回放：把看板 `trade_date` 透传给上游，按「当前方案配置套历史日数据」计算（与上游一致）。
- 环境变量：`MARKET_TIMING_BASE_URL` / `MARKET_TIMING_TIMEOUT_S`（默认 20s）/
  `MARKET_TIMING_CACHE_S`（默认 60s）/ `MARKET_TIMING_USER_SCHEMES_LIMIT`（默认 10）。

### 6.14 按交易日读库（历史视图，2026-12-02）

看板页支持**按交易日切换**：选中历史日后从数据库读当日已落库的看板数据展示。
**这不是回放**：不切换后端模式、不重放 tick、不写库、不轮询，也不影响正在看实时的其他用户。
（回放开关仍在 `/monitor` 页的 `QuoteModeBar`，两者无关。）

**端点**

| 端点 | 作用 |
|---|---|
| `GET /board/dates?limit=30` | 可切换的交易日：库里 `BOARD_SNAPSHOT_TABLES`（6 张展示表）有数据的最近 N 个，**降序**，带每日行数；`today` 用于把“今天”标成实时项。与 `/quote/mode.available_dates`（扫 MDBX 目录）不同 |
| `GET /board/panels?date=YYYYMMDD` | 一次性返回该日完整一帧（结构 = SSE 帧：`{date, groups, columns, model_score_close?}`），前端零适配；`date` 非法 → 400 |

**口径**

- 历史日（`date != 今天`）走 **口径 B**：**跳过封板概率门槛、已入板 latch、竞价表冻结成员**，表里有多少行就展示多少行
  （上下文见 `_snapshot_common.show_all_rows()`，只作用于本线程，latch 关闭后 `admit()` 不会被调用）；
- **封板概率兜底（口径 A，2026-12-02）**：当前准入模型 `limit_up_v3` 只从 20261201 起有分，
  旧交易日是 `limit_up_v2` / `live_clf` / `limit_up_v1` / 旧链路 `strategy_score` 出的。
  历史视图按 **「v3 → v2 → live_clf → v1 → strategy_score」** 取当日**实际有分**的第一列，
  并把准入列的名字改成「封板概率(v2)」「封板概率(v1)」等（`sources.resolve_seal_prob_column` + 
  `columns.panels_columns(seal_prob_label=…)`）；值是落在准入列上展示的，原模型列仍在 `model_values`。
  实时/今天口径**不变**（只看准入列）。跨模型数值**不可比**（v2 与 v3 标定不同，当前门槛 0.8 只对 v3 有意义）；
- 请求今天时仍按**实时口径**（门槛 + latch）返回，避免同一日期两套结果；
- `prev_pool`（昨日池今日）/ 组级四价 / 竞价两列照常按该日计算；历史日的 `prev_pool` 走 `stored → daily` 回退（可接受首次较慢）；
- 没有任何落库数据的日期：返回 200 + 6 张表全空（前端保留表头，行区显示空）。

**前端**

- `BoardToolbar` 的「交易日」下拉 = `实时（今天）` + 历史日期（库里真有数据的，剔除非当天，最多 30 个）；
- 选中历史后显示「历史 · 只读」徽标，**不自动刷新**（一次性 `fetch`，切日期时 abort 旧请求并清旧帧）；
- 历史视图下「隐藏跌破行 / 隐藏涨停」两个前端过滤开关**禁用**（后端已按表内行全量返回，口径 B）。

**守护测试**：`tests/test_board_history.py`（日期列表/降序/limit、历史口径 B、今天仍走门槛、
历史不写 latch、跳过竞价冻结、非法日期 400）。

### 6.15 首次触板/炸板日志（2026-12-09）

看板工具栏「首次触板/炸板日志」进入 `/board/limit-up-log`，按交易日只读展示
`limit_up_first_log`（`(trade_date, ts_code, event_type)` 一行，事件只留第一条）。
行由收盘阶段从盘中快照表导入（`app.audit.snapshot_import`，按 `seal_prob` 阈值），
249 参数与收盘分由 `app.audit.close_fill` 补齐。

| 端点 | 作用 |
|---|---|
| `GET /board/limit-up-log/dates?limit=60` | 有日志的交易日（降序，带触板/炸板行数）与 `today` |
| `GET /board/limit-up-log?date=YYYYMMDD&collapse=true&min_seal_prob=0.837383` | 该日日志行 + `summary`；`collapse=true`（默认）按股票合并（每票一行，炸板信息落 `break_*`），`collapse=false` 返回原始事件行；`min_seal_prob`（0~1，可选）过滤封板概率；**不含** 249 参数文本；非法日期 400 |
| `GET /board/limit-up-log/features?date=&ts_code=&event_type=` | 单行 249 参数（按需展开时才取）；行/参数不存在 404 |

前端从看板进入时带 `?date=`（看板当前选中日）；列表只带主字段，参数按行懒加载。
今天默认 15s 自动刷新（日志仍在写入），历史日期只读不轮询。纯读、不鉴权。
详见 `docs/design/board/board-limit-up-log-page.md`。

**守护测试**：`tests/test_board_first_log.py`。

## 7. 排除口径：北交所 / ST / 退市整理

board 6 张表（含翘板模式逐 tick）在**写入侧与读侧**都剔除以下标的；`/market/*`
与 `/board/close` **不套用**本口径（保持原样）。实现见 `board/exclusions.py`
（判据/状态）与 `board/exclusion_refresh.py`（取数/刷新）。

| 类别 | 判据 | 说明 |
|---|---|---|
| 北交所 | `ts_code` 后缀 `.BJ` | 一直如此 |
| ST | 名称中带 `ST`（不区分大小写） | 覆盖 `ST` / `*ST` / `SST` / `S*ST` / `XD*ST` 等（2026-12-10 由前缀匹配改为包含匹配） |
| 退市整理 | 名称 `^退市` 或 `退$` | 「退市XX」/「XX退」；整理期仍可交易，但 Tushare `stock_st` **不返回**，必须单独判据 |

**按交易日作用域**：名单只对注入它的 `trade_date` 生效；回放历史日不会套用今日名单。

**盘中表的写侧兜底（2026-12-10）**：两张盘中表的入池额外按 `stock_basic.name` 判一次
「名称中带 ST」（`SnapshotBatch.st_by_name`）——即使排除名单未注入（重建/回放脚本、
live 名单 09:35 前未就绪）也不会把 ST 票放进池子；只拦新进，已入表行不删。

**live 取数**：`stock_basic` 当日名称（主判据，同时覆盖 ST 与退市整理）∪ Tushare
`stock_st`（权威补充）。`stock_st` 返回 0 条或异常时，监视任务在 **09:35 前**每
2–5 分钟重试；到点仍为空则只保留名称判据并记 WARNING，不再补拉。

**replay 取数**（每个回放日一次，按 `(mode, date)` 缓存）：

- `bak_basic(D)`（`ts_code,name`）→ 当日名称 → ST 判据；
- `daily(D)`（`ts_code`）− `bak_basic(D)` = 当日**退市整理**股票
  （`bak_basic` 不含整理期股票；该差集已用 `namechange` 逐只校验，含北交所整理股）；
- 非交易日跳过；拉取失败记 WARNING 并本日不过滤，同一日期再次 seek 会重试。

**守护**：`tests/test_board_exclusions.py`（判据/作用域/取数/缓存/09:35 截止/
写侧与读侧剔除）、`tests/test_board_exclude_filter.py`（原有北交所+ST 用例）。

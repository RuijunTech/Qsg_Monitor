# 首板竞价01 取数接口重写：grill 决策记录

> **本文是什么**：2026-09 一次 grill 会话（relentless interview）的决策记录，记录**为什么这么定**、
> 过程中被推翻/辨析过的点、以及后续的数据新鲜度调查。
> **定成什么**：权威契约见 `docs/design/board/board-contract.md` §6；代码见
> `service/app/board/first_board_auction.py`。本文与 §6 冲突时以 §6 为准。

---

## 1. 背景与目标

原看板只有一个 `GET /board/panels`，走 `board/sources.py` 的 6 表通用管线（`BoardFacts`）：
首板竞价要为一堆用不上的字段（盘中四价、连板、容量阈值等）背取数逻辑与降级链。

**决定**：为 `first_board_auction`（首板竞价01）新开一个专用取数端点，
**旧 `/board/panels` 暂时保留**（一个迭代期），前端同批切到新端点。

---

## 2. 决策树（每个决定 + 理由）

| # | 决定点 | 结论 | 理由 |
|---|---|---|---|
| 1 | 废弃到哪一层 | 新开端点 + 新内部取数；旧端点保留 | 旧 6 表抽象是首板竞价的死重；保留旧端点做灰度/回退 |
| 2 | 新端点表范围 | 返回 6 张策略表结构，**仅首板竞价有数据**，其余 5 表 + 资讯组**空** | 复用前端布局，避免前端大改 |
| 3 | 响应结构 | **完全复用** `BoardPanels` 信封（`date/market_time/session/groups`） | 前端 `boardTypes.ts` 零改动 |
| 4 | 空表表示 | `rows=[] / count=0 / seal_rate=null`，表 id/表名/分组保留 | 前端照常渲染表头 + "暂无数据" |
| 5 | 表结构 | **列 = 前端展示的 13 字段**里的 tick 派生列；去掉 §4.4 的 `bid_p/bid_v/upper_limit/pre_close` 中间列 | 那些是 §4 旧设计的入池输入列，本轮只在写入端用、不入表 |
| 6 | 非 tick 字段 | 概念/异动原因/名称/流值/得分/封板概率**不进表**，读取时从各权威源拼 | 它们的更新节奏（盘前/事件库/策略任务）与按 tick 高频写的表不同 |
| 7 | 数据流 | **shm 行情快照 → 表 → 端点只读表**（不直接读 shm） | shm 是覆盖写，09:30 后读不到 `<09:30` 的值；落表才能同时服务当日与历史 |
| 8 | `#1 时间` | 每票 shm 槽 `tick_time_ns(130)` → `HH:MM:SS`，**实时** | 用户明确"共享内存里这条行情的最新 tick 时间" |
| 9 | `#6 涨幅` | `(price − pre_close)/pre_close`，**实时** | tick 当前价与昨收 |
| 10 | `#11 最新价` | shm `price(16)`（= `tick.last_price`），**实时** | — |
| 11 | `#12 竞价涨幅` | 同 #6 公式，但取 **`<09:25:30`** 的 tick，**冻结** | 竞价时点定格 |
| 12 | `#9 金额` | shm `amount(170)`（= `acc_turnover`），**实时** | — |
| 13 | `#13 竞价金额` | 同 #9 字段，取 **`<09:25:30`** 的 tick，**冻结** | 竞价时点定格 |
| 14 | `#6` vs `#11` 不同时点 | **接受**（涨幅用当前价、最新价用竞价价，`涨幅 ≠ (最新价−昨收)/昨收`） | 用户确认 |
| 15 | 实时 vs 冻结集合 | 实时 = `#6/#9/#11`；冻结 = `#12/#13` | 最终版（推翻了早期"只有 #6 实时"的说法） |
| 16 | 写入时机 | `tick_time < 09:25:30`：全 6 列 UPSERT；`>= 09:25:30`：只更已入表行的实时列，**不新增行、不动冻结列** | 防止盘中价误入池 |
| 17 | 入池判据 | 昨日未涨停（`daily_limit.limit_times == 0`）∧ shm `bid_p1 >= upper_limit`，**写入端判定** | 判据不变；判定输入不入表 |
| 18 | `<09:25:30` 冻结值抓取 | 取**最后一条** `<09:25:30` tick，落库 UPSERT 覆盖 | 与"逐条更新"一致；§4.4 的"首条优先"被推翻 |
| 19 | 历史 `?date=` | **只读表**；`#12/#13` 用冻结列；`#6/#9/#11` 是当天最后写入值 | 用户明确"历史仅读数据库" |
| 20 | `market_time` | shm META 最新 tick 时间；历史回退表内当日最大 `time` | 用户明确"tick 时间" |
| 21 | `metrics` / `seal_rate` | 本期**全部 `null`**（`status` 仍 `监控中`） | 聚焦 13 列 |
| 22 | 缺省 `date` | 缺省交易日 = **日历今日**（`sources.panels_trade_date()`）；当日无数据看板为空 | 2026-09-30 起不再回落到上一交易日 |
| 23 | 鉴权 | 沿用 `get_current_user` | 与旧端点一致 |
| 24 | 小数位 | `pct_chg`/`auction_pct` 保留 2 位 | 与旧口径一致 |
| 25 | 前端刷新 | 切新端点 + **2s 轮询** | 后端表持续变化 |
| 26 | 跨仓 P2 | **不做**；`#9/#13` 接受当前 `0.0` | Rust 未写 `OFF_AMOUNT(170)` |

---

## 3. 最终口径（摘要）

表结构、写入规则、13 列逐列映射、响应信封见 **`board-contract.md` §6**（权威）。要点：

```sql
first_board_auction_snapshot(
  trade_date, ts_code, time, pct_chg, amount, price,   -- 实时
  auction_pct, auction_amount,                          -- <09:25:30 冻结
  PRIMARY KEY(trade_date, ts_code))
```

---

## 4. 决策过程中的关键辨析（被纠正 / 推翻 / 澄清）

1. **"只有 `#6 涨幅` 实时、其余全部 `<09:30`"** 被最终版推翻 → 实时集合是 `#6/#9/#11`。
2. **`turnover`（当笔成交额）不可用**：`qsg-aggregation/crates/quote-ingest/src/convert.rs:63`
   `turnover: 0.0`，注释说"由流式引擎按累计增量维护"，但 `pipeline.rs` 从未补算，
   `snapshot_store.rs::update_tick()` 也不写 → 全链路恒 `0.0`。故未采用当笔口径。
3. **shm 字段名对齐**：shm 里没有 `value`、也没有 `bid_p`/`bid_v`（只有 `bid_p1`/`bid_v1`）；
   成交额字段是 `amount(170)`（Python 读），Rust 侧 `update_tick()` 只写到偏移 162 → **P2**。
4. **`first_board_auction_snapshot` 的来源**：不是代码产物——schema 定义在旧 `board-contract.md` §4.4，
   实体表只存在于本地 dev 库（09-22 原型，62 行），随后被回退（`~/qsg-rollback-*.patch`）。
5. **两文档冲突**：`board-intraday-shm.md` §B 记录的决定是"**不做这张表**、锁存留在 Python
   `market/auction.py`、shm ABI 零改动"。本轮决定**废止 §B**，改为"shm → 表 → 端点只读表"。
6. **`#9` 与 `#13` 的区分**：早期担心同值重复，最终靠"实时 vs 冻结"区分（同一字段、不同时点）。
7. **P1/P2**：P2（Rust 不写 `amount(170)`）接受现状；P1（`service` 与 `quote-ingest` 同用户）
   是部署硬前提，未在代码侧改动。

---

## 5. 附：数据新鲜度调查（跨日刷新）

会话后半段追问了 `daily_limit` 与其他表"三天连跑会不会每天刷新"，结论：**服务没有跨日自动推进交易日的机制**。

### 5.1 `daily_limit` 的语义
- 键 = **该盘前数据所服务的交易日**；内容 = **上一交易日**的涨跌停。
- 触发：**服务启动（`main.py::lifespan`）+ 回放切日（`market/context.py::load_for_trade_date`）**，都只各一次。
- 周日启动 → 键=周五、内容=周四；周一（交易日）启动 → 键=周一、内容=周五；
  周一休市启动 → 键=周五、内容=周四（无周一键）。
- `INSERT OR REPLACE`、不删旧行。

### 5.2 各表刷新时机

| 表 | 触发 | 交易日来源 | 连跑三天刷新？ |
|---|---|---|---|
| `stock_basic` | 启动（盘前静态） | 无日期键 | 不需 |
| `daily_limit` / `consecutive_board` | 启动 + 回放切日 | 启动算一次 | **否** |
| `auction_limit` | 每 tick，09:30 后每日 flush 一次 | `_current_trade_date()`（live 下重算 `today()`） | 键会变，但源不跨日 |
| `seal_event` / `stock_status` / `kline_bar` | 每批信号 | `signal_ingest._date`（启动定一次） | **否** |
| `strategy_score` | 无调用方（A4 未接） | — | 无产出 |
| `first_board_auction_snapshot` | 0.5s 轮询 | `signal_ingest._date` | **否** |

**根因**：交易日要么在启动时算一次（`live_trade_date`、`SignalIngestManager._date`），
要么在 `start()` 时定一次；只有 `auction_limit` 用每次重算的 `today()`。且 live 模式的 MDBX 目录
`MDBX_ROOT/<date>` 在启动时固定，行情源本身也不跨日。因此系统**依赖每天（盘前）重启后端**或切回放。

### 5.3 未决/待办
- **A6 回补**：从未经过"启动/回放"的日期，`daily_limit` 为空 → 连板/首板分组退化为"一律首板"；
  需要一次性回补脚本（目前没有）。
- **跨日不刷新**：需要"交易日切换时重新加载 `prev_limit_up` 并落 `daily_limit`"的机制（目前没有）。
- **跌停也算"昨日未涨停"**：`limit_type='D'` 的票 `limit_times` 通常为 0 → 会进首板竞价池；
  沿用旧口径，未改。
- **09:25 入池必须用撮合价，不能用 `bid_p1`**：撮合后买一可能比涨停价低一档
  （2026-09-24 000910：撮合价 8.34=涨停价，`bid_p1` 8.33），旧实现按 `bid_p1` 判据会跳过该时刻
  → 竞价涨幅/金额冻结成空/0。
- **入池后不回退（2026-09-24 修订）**：09:25 撮合前闪现涨停价（虚拟 `bid_p1 ≥ 涨停价`）
  但 09:25 撮合未成交在涨停价的临时行，在 `09:25–09:25:30` 撮合结算窗口内按撮合价重判并**删除**
  （否则全表噪声：2026-09-24 曾 94/99 行为临时行，如 000509 四列全空/0）；
  **09:25 确认后**（撮合价 ≥ 涨停价）即使之后炸板也不回退（`>=09:25:30` 只更新实时列）。

---

## 6. 实现落点

| 层 | 文件 |
|---|---|
| 表结构 | `service/app/persistence/schema.py`（DDL + MIGRATIONS 补 `auction_pct/auction_amount`） |
| 写入端 | `service/app/board/first_board_auction.py::update_snapshot`（挂 `quote/signal_ingest.py::_poll_loop`） |
| 读取端 | `service/app/board/first_board_auction.py::build_rows / build_panels` |
| 路由 | `service/app/board/router.py::GET /board/first-board-auction` |
| 前端 | `frontend/lib/useBoardPanels.ts`（切路由 + 2s 轮询） |
| 测试 | `service/tests/test_first_board_auction.py`（+ 恢复 `test_board_columns/panels` 的文档比对） |
| 契约 | `docs/design/board/board-contract.md` §6（§4 标废止）、`board-intraday-shm.md` §B 标废止 |

## 7. 部署前提
- **P1 硬前提**：`service` 与 `quote-ingest` 必须同用户，否则 shm 读不到、新表恒空。
- 服务须在 `<09:25:30` 窗口内运行，否则当天补不回来。

---

## 8. 相关：首板盘中03

首板盘中03 与竞价表**各自独立**（新文件 `service/app/board/first_board_intraday.py`），由路由
`GET /board/first-board-auction` 把两个 builder 的 `{date, groups}` 按 `table.id` 合并返回。
盘中表的全部决策见 `docs/design/board/board-first-board-intraday-endpoint.md`。

两个新端点响应均**不含 `market_time/session`**（`BoardPanels` 只留 `{date, groups}`）；旧 `/board/panels` 不动。

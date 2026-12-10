# 首板盘中03 取数：grill 决策记录

> **本文是什么**：「首板盘中03」的 grill 决策记录（为什么这么定、被推翻的备选）。
> **定成什么**：权威契约见 `docs/design/board/board-contract.md` §6；代码见
> `service/app/board/first_board_intraday.py`。
> 与竞价表的关系（同一路由合并）见 `docs/design/board/board-first-board-auction-endpoint.md`。

---

## 1. 背景与目标

在「首板竞价01」（09:25 竞价涨停）之外，新增「首板盘中03」——**盘中触板并封住**的首板股。
与竞价表**各自独立**（独立文件 / 独立表 / 独立写入端），但共享同一个前端端点与响应形状。

目标：旧 `/board/panels` 已删除；前端 URL 不变；两张表一起出现在首板组。

---

## 2. 决策树（每个决定 + 理由）

| # | 决定点 | 结论 | 理由 |
|---|---|---|---|
| 1 | 定位 | 新端点**并入**已有 `GET /board/first-board-auction`，不单独暴露路由 | 前端零改动；两张表同组 |
| 2 | 代码组织 | **新文件** `first_board_intraday.py`，与 `first_board_auction.py` 各自独立 | 保持各表逻辑独立，互不拖累 |
| 3 | 合并位置 | 路由层调两个 builder，按 `table.id` 合并成一份 `{date, groups}` | 合并只发生一次、薄薄一层 |
| 4 | 响应形状 | 两个 builder 都返回 6 表信封（各自只填自己那张） | 同构易合并 |
| 5 | 表 | `first_board_intraday_snapshot`，列同竞价表 | 对称，便于后续填值 |
| 6 | 预留列 | `auction_pct/auction_amount` **保留但当前不填**（恒 null） | 用户："后续再来填值" |
| 7 | 触发/成员 | **实时视图**：`tick_time >= 09:30` ∧ 昨日未涨停 ∧ `price >= 涨停价` 才有行；**炸板即 DELETE** | `is_sealed` 只在状态边沿更新、可能滞后；`price` 每 tick 刷新 |
| 8 | 判据统一 | 用 `price >= upper_limit`（**不用 `is_sealed`**） | 前者每 tick 刷新、与展示同源 |
| 9 | `#1 时间` | **实时** tick 时间（同竞价表） | 用户明确 |
| 10 | 冻结列 | **无**；不记"首次触板" | `#1` 已实时、13 列里无"触板涨幅"展示位 |
| 11 | `#12/#13` | 表预留列，当前恒 `null`（"暂时没有"） | 用户明确 |
| 12 | `#6/#9/#11` | 实时（同竞价表：`#6=(price−pre_close)/pre_close`） | 用户明确"同竞价表" |
| 13 | 非 tick 列 | 概念/异动原因/名称/流值/得分/封板概率**读取时从原来源拼** | 同竞价表 |
| 14 | 历史 | 只读表 → 留下"当天最后一次轮询仍封板"的票（≈收盘仍封板） | 写入端 DELETE 语义的自然结果 |
| 15 | 窗口 | 只判 `>= 09:31`（2026-12-10 由 `>=09:30` 调整，09:30 那拍是竞价撮合尾巴）；`<09:31` 一个字节都不动 | 与竞价表按时间切开、不重叠 |
| 16 | 写入共享 | `_poll_loop` 每 0.5s **只读一份 shm 快照**，传给两个写入端 | 避免重复读 6000 槽 |

**同时追加的决定**：新端点响应**删除 `market_time/session`**（`BoardPanels` 只留 `{date, groups}`），
前端类型与页头同步删；旧 `/board/panels` 已删除。

---

## 3. 最终口径

### 3.1 表结构

```sql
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
)
```

### 3.2 写入规则（实时视图）

| 规则 | 说明 |
|---|---|
| 窗口 | **仅 `tick_time >= 09:31`** 才读写；`<09:31`（含 `tick_ns <= 0`、09:30 竞价撮合尾巴）一个字节都不动 |
| 入池判据 | 昨日未涨停（`daily_limit.limit_times == 0`）∧ `price > 0` ∧ `upper_limit > 0` ∧ `price >= upper_limit` |
| 满足 | UPSERT `time/pct_chg/amount/price`（预留列不动） |
| 不满足且行存在 | **DELETE**（炸板/回落即从视图移除） |
| 无 shm 槽的票 | **不主动删**（避免误删） |
| 历史 | 只读表 → ≈收盘仍封板 |

> **2026-12-02 追加（排除）**：竞价涨停 ∧ 开盘即涨停的标的（一字板 / 开盘封板）不入池，
> 触板与分数驱动两条通道都拦；已入表的行仍不删。判据与实现见
> `docs/design/board/board-contract.md` §6「盘中表排除」，代码在
> `sources.load_auction_open_limit` + `_snapshot_common.write_intraday_snapshot`。
> 另：该版本后写入语义已改为「只增不删」（上表 DELETE 行为作废），以 `board-contract.md` 为准。

### 3.3 共享脚手架
两份 builder 共用的基础件（数值/时间/连接/读表组行/响应信封）抽到
`service/app/board/_snapshot_common.py`；各表的池规则与写入窗口留在各自文件。

---

## 4. 关键辨析（被纠正 / 推翻 / 澄清）

1. **早期选"两个端点各自独立、前端并行合并"，后改为"前端一次调用、后端合并"** → 最终：两个 builder 独立、**路由合并**、只暴露一条路由。中途还一度考虑"并入 `first_board_auction.py`"，最终否决（保持文件独立）。
2. **`is_sealed` 判据被推翻**：shm 的 `is_sealed` 只在封板状态边沿更新、可能滞后；改用每 tick 刷新的 `price >= upper_limit`。
3. **"首次触板"记录被去掉**：既然 `#1` 实时、无冻结列、成员只看当前价，触板记录既无展示位也无判据用途。
4. **冻结列被去掉**：早期照搬竞价"shm→表→冻结列"，实际 13 列里没有"触板涨幅"的展示位。
5. **`#12/#13` 不给值**：用户明确"暂时没有"，但**列保留**（后续再填）。
6. **`market_time/session` 被删**：用户明确新端点不要这两个字段（旧端点不动）。

---

## 5. 实现落点

| 层 | 文件 |
|---|---|
| 表结构 | `service/app/persistence/schema.py`（新增 `first_board_intraday_snapshot`） |
| 写入端 | `service/app/board/first_board_intraday.py::update_snapshot`（挂 `quote/signal_ingest.py::_poll_loop`） |
| 读取端 | `service/app/board/first_board_intraday.py::build_rows / build_panels` |
| 合并 | `service/app/board/router.py::_merge_panels` + `GET /board/first-board-auction` |
| 共享件 | `service/app/board/_snapshot_common.py` |
| 前端 | `frontend/lib/boardTypes.ts`、`frontend/app/board/page.tsx`（删 `market_time/session`） |
| 测试 | `service/tests/test_first_board_intraday.py` |
| 契约 | `docs/design/board/board-contract.md` §6 |

## 6. 部署前提
- **P1 硬前提**：`service` 与 `quote-ingest` 必须同用户，否则 shm 读不到、新表恒空。
- 盘中表须在盘中运行，否则当天补不回来。

---

## 7. 附：午休期间的"快照 tick"（数据源行为）

回放数据 `service/data/replay/20260910/limit_tick.csv` 显示：**11:30–13:00 午休期间仍每分钟/每半分钟
推一条 tick**，但字段值**完全冻结在 11:30 的收盘状态**（`price/acc_volume/acc_turover/match_item/bid_*` 全不变），
`13:00` 起才变化。例（600359，午休每 30s 一条）：

```
11:30:00.000  price=9.64  acc_vol=10047060000  acc_turover=96853658  match_item=4114
12:18:39.000  price=9.64  acc_vol=10047060000  acc_turover=96853658  match_item=4114   ← 完全相同
13:00:00.000  price=9.64  acc_vol=10051060000  acc_turover=96892218  match_item=4116   ← 开始变化
```

**这不是成交**，是行情源的周期快照/心跳。对本表的影响：`#1 时间` 会显示午休时刻（如 `12:18:39`），
看着像在动、实际价格未变。**当前未做特殊处理**（照原样显示）；如需"午休跳过"，在写入端对
`11:30:00 <= tick_time < 13:00:00` 跳过即可。

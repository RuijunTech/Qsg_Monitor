# 连板竞价05 取数：grill 决策记录

> **本文是什么**：「连板竞价05」的 grill 决策记录。
> **定成什么**：权威契约见 `docs/design/board/board-contract.md` §6；代码见
> `service/app/board/consecutive_auction.py`。
> **模板参考**：`docs/design/board/board-first-board-auction-endpoint.md`（首板竞价01）——
> 本表与它**完全对称**，唯一差别是入池判据。

---

## 1. 背景与目标

在「首板竞价01」（09:25 竞价涨停，昨日未涨停）之外，补「连板竞价05」——**昨日已涨停（打板）**、
今日 09:25 竞价仍涨停的票。与竞价01 共用同一响应与前端页面，只是多填一张表。

---

## 2. 决策（全部沿用竞价01 模板，逐条确认）

| # | 决定点 | 结论 |
|---|---|---|
| 1 | 命名与复用 | 新文件 `service/app/board/consecutive_auction.py` + 表 `consecutive_auction_snapshot`；复用 `_snapshot_common.py`；写入端挂 `_poll_loop` |
| 2 | 池规则 | **昨日涨停（`daily_limit.limit_times >= 1`）∧ 09:25 竞价价 ≥ 涨停价（`bid_p1 >= upper_limit`）** |
| 3 | 窗口/字段 | `<09:30` 全列 UPSERT（含冻结列 `auction_pct/auction_amount`）；`>=09:30` 只更已入表行的实时列、**不新增行**；缺失写 NULL |
| 4 | 合并路由 | **并进现有 `GET /board/first-board-auction`**（该路由现在返回首板组 + 连板组；前端零改） |
| 5 | 前端 | 连板竞价05 直接出现在同一 board 页面的"连板组"下 |
| 6 | 连板专属列 | **本期不加**（一进二 / 二进三等进板阶段），13 列口径与竞价01 相同 |

**唯一差异**：池判据从 `limit_times == 0`（首板）变成 `limit_times >= 1`（连板）。

---

## 3. 实现落点

| 层 | 文件 |
|---|---|
| 表结构 | `service/app/persistence/schema.py`（新增 `consecutive_auction_snapshot`） |
| 写入端 | `service/app/board/consecutive_auction.py::update_snapshot` → `_snapshot_common.write_auction_snapshot(..., lambda times: times >= 1)` |
| 读取端 | `service/app/board/consecutive_auction.py::build_rows / build_panels` |
| 合并 | `service/app/board/router.py`（`_merge_panels` 的 payloads 增加该 builder） |
| 写入挂载 | `service/app/quote/signal_ingest.py::_poll_loop`（同一个 0.5s 心跳、同一份 shm 快照） |
| 测试 | `service/tests/test_consecutive_auction.py` |

**约定**：为容纳更多策略表，写入逻辑已抽成 `_snapshot_common.write_auction_snapshot` /
`write_intraday_snapshot`；各表文件只保留"表名 + 池判据"。加下一张表时按此模板照做。

## 4. 部署前提
- **P1 硬前提**：`service` 与 `quote-ingest` 必须同用户，否则 shm 读不到、新表恒空。
- 须在 `<09:30` 窗口内运行，否则当天补不回来。

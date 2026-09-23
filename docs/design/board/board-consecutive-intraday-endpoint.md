# 连板盘中06 取数：grill 决策记录

> **本文是什么**：「连板盘中06」的 grill 决策记录。
> **定成什么**：权威契约见 `docs/design/board/board-contract.md` §6；代码见
> `service/app/board/consecutive_intraday.py`。
> **模板参考**：`docs/design/board/board-first-board-intraday-endpoint.md`（首板盘中03）——
> 本表与它**完全对称**，唯一差别是入池判据。

---

## 1. 背景与目标

在「首板盘中03」（盘中触板并封住的首板）之外，补「连板盘中06」——**昨日已涨停（打板）**、
今日盘中触板并封住的票。与盘中03 共用同一响应与前端页面，只是多填一张表（连板组）。

---

## 2. 决策（全部沿用盘中03 模板，逐条确认）

| # | 决定点 | 结论 |
|---|---|---|
| 1 | 命名与复用 | 新文件 `service/app/board/consecutive_intraday.py` + 表 `consecutive_intraday_snapshot`；复用 `_snapshot_common.py`；写入端挂 `_poll_loop` |
| 2 | 池规则 | **昨日涨停（`daily_limit.limit_times >= 1`）∧ `>=09:30` ∧ 当前价 ≥ 涨停价** |
| 3 | 成员语义 | **实时视图**：满足才有行，炸板/回落即 DELETE；`<09:30` 一个字节都不动 |
| 4 | 冻结列 | **无**；`#1` 实时、`#12/#13` 为预留列（当前恒 null） |
| 5 | 合并路由 | **并进现有 `GET /board/first-board-auction`**（前端零改） |
| 6 | 连板专属列 | **本期不加**（一进二 / 二进三等） |

**唯一差异**：池判据从 `limit_times == 0`（首板）变成 `limit_times >= 1`（连板）。

---

## 3. 实现落点

| 层 | 文件 |
|---|---|
| 表结构 | `service/app/persistence/schema.py`（新增 `consecutive_intraday_snapshot`） |
| 写入端 | `service/app/board/consecutive_intraday.py::update_snapshot` → `_snapshot_common.write_intraday_snapshot(..., lambda times: times >= 1)` |
| 读取端 | `service/app/board/consecutive_intraday.py::build_rows / build_panels` |
| 合并 | `service/app/board/router.py`（`_merge_panels` 的 payloads 增加该 builder） |
| 写入挂载 | `service/app/quote/signal_ingest.py::_poll_loop`（同一个 0.5s 心跳、同一份 shm 快照） |
| 测试 | `service/tests/test_consecutive_intraday.py` |

**至此连板组两张表齐了**（连板竞价05 + 连板盘中06）；剩余占位表：翘板模式04、容量模式02。

## 4. 部署前提
- **P1 硬前提**：`service` 与 `quote-ingest` 必须同用户，否则 shm 读不到、新表恒空。
- 须在盘中运行，否则当天补不回来。

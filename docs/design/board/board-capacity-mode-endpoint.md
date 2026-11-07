# 容量模式02 取数：grill 决策记录

> **本文是什么**：「容量模式02」的 grill 决策记录（含一次**重新定义**）。
> **定成什么**：权威契约见 `docs/design/board/board-contract.md` §6.11；代码见
> `service/app/board/capacity_mode.py`。

---

## 1. 背景与重新定义

旧契约（`board-contract.md` §3）把 `capacity_mode` 定义为「流通市值 ≥ 50亿 **或** 成交额 ≥ 5亿」，
且"是否要求有板"**待业务确认**。**2026-09 重新定义**为：

> **流通市值 ≥ 50亿 ∧ 昨日成交额 ≥ 5亿 ∧ 今日涨幅 ≥ 7%**，**不要求今日有板**。

（注意：由 `或` 改为 `且`；成交额由"今日"改为"**昨日**"；取消有板要求。）

## 2. 决策

| # | 决定点 | 结论 |
|---|---|---|
| 1 | 池规则 | 流通市值 ≥ 50亿 ∧ **昨日**成交额 ≥ 5亿 ∧ 今日涨幅 ≥ 7%（不要求有板） |
| 2 | 数据源 | shm 全市场快照（最新价/涨幅）＋ HistCache（流通市值、昨日成交额）；**走 shm 模板**，不需 tick 流 |
| 3 | 候选范围 | **扫全市场**（+7% 的票可能不在原关注集合内） |
| 4 | 视图 | **实时视图**：满足三条件才有行，不满足即 DELETE |
| 5 | 昨日成交额 | 见 §3（按 `limit_date` 精确取，新增 `StockHist.prev_amount`） |
| 6 | `#1/#6/#9/#11` | 实时（`#9` = shm `amount(170)`，当前 `0.0`） |
| 7 | 冻结列 / `#12#13` | 无冻结列；`#12/#13` 预留 `null` |
| 8 | 合并路由 | 并进 `GET /board/first-board-auction`（落在**容量组**） |

## 3. 关键辨析：「昨日成交额」怎么取

`HistCache.data[ts].amount` 是**近5日成交金额（千元，Tushare `daily.amount` 原值）**，按 `trade_dates`（**降序**）排列：

```
dates = [今天, 昨交易日, 前交易日, …]        # get_trade_dates(..., end=today) 降序
amount = [今天的, 昨交易日的, …]             # 但 Tushare daily 收盘后才有 → 盘前 amount[0]=0
```

`amount[0]` 到底是哪天**取决于构建时刻**（盘前 / 非交易日启动 / 收盘后重建），不能机械取 `amount[0]` 或 `amount[1]`。

**采用方案 (c)**：`main.py::build_sector_engine` 已经把**昨交易日**算成 `limit_date`
（`limit_date = trade_dates[1]`，也正是拉 `limit_list_d` 用的那天），所以在 `HistCache` 构建时按它精确取：

```python
# sector/hist_cache.py
@dataclass
class StockHist:
    ...
    prev_amount: float = 0.0   # 昨交易日成交额（千元，Tushare daily.amount 原值）

# _assemble(..., limit_date)：prev_day = daily_by_date.get(limit_date, {})
#     prev_amount = float(prev_day[ts]["amount"]) if ts in prev_day else 0.0
```

`board/sources.py::load_prev_amount()` 再把它换算成**元**（千元 ×1e3），与 `load_float_mv()` 同单位。

> 单位陷阱（2026-11 修正）：Tushare `daily.amount` 是**千元**、`daily_basic.circ_mv` 是**万元**。
> 早期实现把 `amount` 也当万元（×1e4），导致昨日成交额被放大 10 倍、容量表入池门槛实际只有 5000 万。

**被否决的方案**：(a) 取第一个非零 `amount`（收盘后重建会漂到"今天"）；(b) 固定 `amount[1]`（非交易日启动会取到前天）。

## 4. 实现落点

| 层 | 文件 |
|---|---|
| 昨日成交额字段 | `service/app/sector/hist_cache.py`（`StockHist.prev_amount` + `_assemble(..., limit_date)`） |
| 读取 helper | `service/app/board/sources.py::load_prev_amount`（千元 → 元，×1e3） |
| 表结构 | `service/app/persistence/schema.py`（新增 `capacity_mode_snapshot`） |
| 写入端 | `service/app/board/capacity_mode.py::update_snapshot`（挂 `quote/signal_ingest.py::_poll_loop`） |
| 读取端 | `service/app/board/capacity_mode.py::build_rows / build_panels` |
| 合并 | `service/app/board/router.py`（`_merge_panels` 的 payloads 增加该 builder） |
| 测试 | `service/tests/test_capacity_mode.py` |

阈值可用环境变量覆盖：`BOARD_CAPACITY_FLOAT_MV`（默认 `5e9`）、`BOARD_CAPACITY_AMOUNT`（默认 `5e8`）、
`BOARD_CAPACITY_PCT_CHG`（默认 `7`）。

## 5. 部署前提
- HistCache（含 `prev_amount`）由**盘前** `build_sector_engine` 构建；未构建时 `load_float_mv/load_prev_amount`
  返回空 → 容量表为空。
- 本表走 shm，受 **P1**（同用户）约束；`#9` 受 **P2**（`amount(170)` 未写 → `0.0`）影响。

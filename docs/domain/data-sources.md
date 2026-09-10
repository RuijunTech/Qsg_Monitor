# 数据来源与字段定义

> 本文档定义业务概念与实际数据字段的对应关系，是开发实现的参考依据。
> 概念定义见 market-concepts.md 和 board-concepts.md。

---

## 数据来源概览

| 数据源 | 类型 | 延迟 | 主要用途 |
|---|---|---|---|
| `/srv/quote` 实时 tick | 实时行情 | 毫秒级 | 价格、封单量、涨跌停价 |
| `/srv/quote` MDBX 落库 | 历史行情 | 分钟级（落库延迟） | 历史 tick 回溯 |
| Tushare `limit_list_d` | 日频 | 收盘后 T+1 | 涨停列表、连板天数、炸板次数 |
| Tushare `ths_index` | 日频 | 收盘后 T+1 | 板块成分股、板块行情 |
| Tushare `stk_auction` | 盘前 | 9:25 后 | 集合竞价数据 |
| Tushare `dc_daily` | 日频 | 收盘后 T+1 | 个股日频行情（换手、市值等） |
| Tushare `kpl_list` | 日频 | 盘中/收盘后 | 开板龙虎榜 |

---

## 实时 tick 字段（`/srv/quote` JSON 流 / MDBX）

字段来源：`StockTickData`（见 `/srv/quote/src/quote_types.h`）

| 业务概念 | 字段名（JSON） | 字段名（CSV 导出） | 类型 | 单位 | 说明 |
|---|---|---|---|---|---|
| 股票代码 | `code` | `code` | string | — | 6 位纯代码（无交易所后缀） |
| 行情时间 | `time` | `time` | string | HH:MM:SS.mmm | |
| 最新价 | `price` | `price` | float | 元 | |
| 前收盘价 | `preClose` | `pre_close` | float | 元 | |
| 开盘价 | `open` | `open` | float | 元 | |
| 最高价 | `high` | `high` | float | 元 | |
| 最低价 | `low` | `low` | float | 元 | |
| **涨停价** | `upLimit` | `upper_limit` | float | 元 | |
| **跌停价** | `downLimit` | `lower_limit` | float | 元 | |
| 累计成交量 | `volume` | `acc_volume` | int | 手（100股） | 当日累计 |
| 累计成交额 | `amount` | `acc_turover` | int | 元 | 当日累计 |
| 成交笔数 | `matchItems` | `match_item` | int | 笔 | |
| **买一价** | `bid_p1`（JSON 解析后） | `bid_p1` | float | 元 | |
| **买一量（封单量）** | `bid_v1`（JSON 解析后） | `bid_v1` | int | **股**（非手） | 封板力度的核心字段；`quote_types.h` `BidVolume` 原始单位为股 |
| **卖一价** | `ask_p1`（JSON 解析后） | `ask_p1` | float | 元 | |
| **卖一量** | `ask_v1`（JSON 解析后） | `ask_v1` | int | **股**（非手） | |
| 接收序号 | `recvIdx` | `recv_idx` | int | — | 当日递增，用于增量消费 |
| 发送序号 | `sendIdx` | `send_idx` | int | — | 全局递增，用于跨类别排序 |

> **注意**：tick JSON 流中 `bid_p1`~`bid_p10` / `ask_p1`~`ask_p10` 以及对应 `bid_v1`~`bid_v10` / `ask_v1`~`ask_v10` 在 JSON 中以对象展开，CSV 导出为独立列。

---

## 代码格式映射

实时 tick 使用 6 位纯代码（如 `000523`），Tushare 使用带交易所后缀的 ts_code（如 `000523.SZ`）。

| 前缀 | 交易所 | ts_code 格式 |
|---|---|---|
| `6xxxxx` | 上交所（SH） | `6xxxxx.SH` |
| `0xxxxx` / `3xxxxx` | 深交所（SZ） | `0xxxxx.SZ` / `3xxxxx.SZ` |
| `8xxxxx` / `4xxxxx` | 北交所（BJ） | `8xxxxx.BJ` / `4xxxxx.BJ` |

代码实现：`service/app/quote/codes.py` → `to_ts_code(code: str) -> str`

---

## Tushare `limit_list_d` 字段

接口文档：https://tushare.pro/document/1?doc_id=463

| 业务概念 | 字段名 | 类型 | 说明 |
|---|---|---|---|
| 交易日 | `trade_date` | string | YYYYMMDD |
| 股票代码 | `ts_code` | string | 带交易所后缀 |
| 股票名称 | `name` | string | |
| 收盘价 | `close` | float | 元 |
| 涨跌幅 | `pct_chg` | float | % |
| **连板天数** | `limit_times` | int | 1=首板，2=二板，以此类推 |
| **涨停类型** | `limit` | string | `U`=涨停，`D`=跌停，`Z`=炸板 |
| 封板状态描述 | `up_stat` | string | 如 `1/1`（1次封板/1次触板） |
| **炸板次数** | `open_times` | int | 当日触板后开板次数 |
| 首次封板时间 | `first_time` | string | HHMMSS |
| 最后封板时间 | `last_time` | string | HHMMSS |
| 封板金额 | `limit_amount` | float | 万元，买一档封单市值 |

**常用过滤条件**：
- 昨日涨停：`limit = 'U'`
- 首板：`limit_times = 1`
- 连板：`limit_times >= 2`
- 真实涨停（未炸板）：`limit = 'U'` 且 `open_times = 0`

---

## Tushare `ths_index` / `ths_daily` 板块字段

| 业务概念 | 接口 | 字段名 | 说明 |
|---|---|---|---|
| 板块代码 | `ths_index` | `ts_code` | 同花顺板块代码 |
| 板块名称 | `ths_index` | `name` | |
| 板块类型 | `ths_index` | `type` | `N`=概念，`I`=行业 |
| 板块成分股 | `ths_member` | `code` | 成分股代码列表 |
| 板块今日涨跌幅 | `ths_daily` | `pct_change` | % |
| 板块今日成交额 | `ths_daily` | `turnover_rate` | — |

---

## Tushare `dc_daily` 个股日频字段

| 业务概念 | 字段名 | 类型 | 单位 | 说明 |
|---|---|---|---|---|
| 换手率 | `turnover_rate` | float | % | |
| 流通市值 | `float_mv` | float | 万元 | |
| 总市值 | `total_mv` | float | 万元 | |
| 量比 | `volume_ratio` | float | — | 当日量 / 过去5日均量 |

---

## 衍生字段（系统计算，非原始数据）

以下字段由系统根据原始数据实时或定时计算，不直接来自数据源：

| 字段 | 计算来源 | 计算逻辑 | 说明 |
|---|---|---|---|
| `is_limit_up` | tick | `price >= upper_limit` | 当前是否触板 |
| `is_sealed` | tick | `price >= upper_limit AND bid_v1 > 0` | 当前是否封板 |
| `is_open_sealed` | tick（9:30 首 tick） | `open >= upper_limit` | 是否开盘封板 |
| `pct_change` | tick | `(price - pre_close) / pre_close` | 实时涨幅 |
| `seal_ratio` | tick + Tushare 日频 | `bid_v1 / float_shares` | 封单量占流通盘比例（待实现）|
| `ts_code` | tick `code` | `to_ts_code(code)` | 代码格式转换 |

---

## 新闻事件数据源（event-stocks-3d）

> 完整字段定义见 [event-news.md](./event-news.md)。

| 项目 | 说明 |
|---|---|
| 本地路径 | `/home/huajun/ai_projects/event-stocks-3d/` |
| NAS 备份 | `/nas/event-stocks-cj/` |
| 主要文件 | `02_event_stocks_recent_3d.csv`（最近 3 天，每小时更新）|
| 更新方式 | `cd /home/huajun/ai_projects/event-stocks-3d && git pull` |
| 更新检查 | 读 `水位.json` 的 `exported_at` 字段 |

**关键字段快查**：

| 字段 | 含义 | 过滤建议 |
|---|---|---|
| `code` | 股票代码（ts_code 格式，如 `300604.SZ`）| 与 tick 代码转换：`to_ts_code()` |
| `main_id` | 事件唯一 ID | 同一事件多行共享 |
| `topic_name` | 事件标题 | 展示给用户 |
| `heat` | 热度 3–10 | `>= 7` 为重要事件 |
| `if_chance` | 机会标记 0/1 | `1` = 有交易机会 |
| `star_score` | 关联星级 0.5–5.0 | `>= 4` = 核心直接关联 |
| `direct_core` | Y/N | `Y` 等价于 `star_score >= 4` |
| `reason` | 关联逻辑说明 | 直接展示给用户 |

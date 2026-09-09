# 实时行情接入 + 三条件识别 + 展示（设计方案）

- 日期：2026-09-09
- 状态：已批准，进入实现
- 范围：Qsg_Monitor `service/`（Python/FastAPI）+ `frontend/`（Next.js）
- 方向：先用 Python 实现全部功能；后续把日内高速行情中对计算有压力的部分逐步迁移到 `hlib_rs` / `qsg-aggregation`（Rust）

## 1. 背景与目标

在 Qsg_Monitor 平台上接入实时行情并展示，识别并提示三类打板标的：

1. 当日涨幅超过 8%
2. 开盘封板（开盘价即涨停）
3. 连板（昨日涨停且今日再次触及涨停）

开发期用 `/srv/quote` 下的落地行情（MDBX 库）做模拟回放；生产期消费实时 JSON 流。

## 2. 数据源调研结论（`/srv/quote`，只读）

### 2.1 实时 JSON 流
- 地址 `127.0.0.1:51567`，TCP，JSON Lines（每行一条 JSON，`\n` 结尾）
- 类别 `tick` / `order` / `index`
- **坑**：`order` 行有两个 `type` 键，必须先用正则 `^\{"type":"(tick|order|index)"` 取第一个判类别
- 只推连接后的新数据，不重放历史；服务仅工作日 09:00–16:00 运行

### 2.2 落库 MDBX
- `/srv/quote/data/<YYYYMMDD>/mdbx.dat` + `mdbx.lck`，按交易日分目录
- 子库 `tick`/`order`/`index`/`meta`，key 为 `RecvIdx`（每类别独立递增）
- 读取工具：`/srv/quote/bin/quote_query`、`/srv/quote/bin/quote_export`

### 2.3 关键阻塞与绕过（已验证）
- **根因**：libmdbx 即使 `MDBX_RDONLY` 只读模式，打开时仍对 `mdbx.lck` 用 `O_RDWR|O_CREAT`（需目录/锁文件写权限）。仅开放读权限无效。
- **绕过**：`mdbx.dat` 是稀疏文件（apparent 24G，实际占用极小）。`cp --sparse=always` 秒级复制到本地可写目录后，`quote_query` / `quote_export` 正常读取。
- 真实数据规模（20260909）：tick 822 万、order 1.05 亿、index 156 万。

### 2.4 tick 字段（来自 `quote_types.h`）
`Code`(6位纯代码) / `Time` / `Price`(最新价) / `PreClose`(前收) / `Open`(开盘) / `High` / `Low` / `UpperLimitPrice`(涨停) / `LowerLimitPrice`(跌停) / `SendIdx` / `RecvIdx`。

## 3. 总体架构与数据流

```
开发期（回放真实落库）:
  /srv/quote/data/<日期>/mdbx.dat
    → cp --sparse 到本地可写目录（绕过 lck 写锁）
    → quote_export 导出 tick CSV
    → CsvReplayQuoteSource 按时序逐行回放

生产期（实时流）:
  127.0.0.1:51567 JSON Lines
    → LiveJsonQuoteSource 逐行消费 tick

统一接口 QuoteSource（异步，产出 QuoteTick）
    → QuoteConditionEngine（三条件识别，纯逻辑 + per-symbol 跨日状态）
    → 命中 QuoteAlert → 复用现有 RecordBus
    → 现有 SSE 端点（新增 quote_alert 事件）
    → 前端 /monitor 新增「打板看板」三列视图
```

设计接缝：`QuoteSource` 抽象隔离数据来源；`QuoteConditionEngine` 是纯逻辑 + 少量状态，日后可原样移植到 Rust。

## 4. 模块划分（新增 `service/app/quote/`）

| 文件 | 职责 |
|---|---|
| `quote/models.py` | `QuoteTick`（Pydantic）、`QuoteAlert`、`AlertKind` 枚举 |
| `quote/source.py` | `QuoteSource` 抽象基类：`async def stream() -> AsyncIterator[QuoteTick]` |
| `quote/csv_replay.py` | `CsvReplayQuoteSource`：读导出 tick CSV，按 `time`/`RecvIdx` 排序回放，可调速 |
| `quote/live_json.py` | `LiveJsonQuoteSource`：连 51567，正则取类别 + 解析 tick，断线重连 |
| `quote/export.py` | `cp --sparse` + `quote_export` 导出 CSV 的子进程封装 |
| `quote/conditions.py` | `QuoteConditionEngine`：三条件识别，产出 `QuoteAlert` |
| `quote/prev_limit.py` | 从 Tushare `limit_list_d` 取昨日涨停集合 + 连板天数，带缓存 |
| `quote/routes.py` | 手动触发导出/回放的运维接口（可选） |

每文件单一职责、<400 行。

## 5. 三条件识别逻辑与去重

常量：`PCT_CHANGE_THRESHOLD = 0.08`。

- **涨幅>8%**：`preClose > 0` 且 `price / preClose - 1 > 0.08`
- **开盘封板**：`open > 0` 且 `upLimit > 0` 且 `open >= upLimit`
- **连板**：`ts_code ∈ 昨日涨停集合(Tushare limit_list_d, limit='U')` 且 `price >= upLimit`；alert 携带 `limit_times + 1`（如"二板"）

去重/状态：
- 引擎持有内存 `dict[code, set[AlertKind]]`，每只股票每种条件**当日只报首次命中**，避免 tick 洪水刷屏。
- 状态跨 tick 保留，日初清空。

代码归一：落库 `603895` ↔ Tushare `603895.SH`。规则 `6xxxxx→.SH`、`0/3xxxxx→.SZ`、`8/4xxxxx→.BJ`。

## 6. 展示（前端）

- 后端 SSE 事件新增类型 `quote_alert`，payload 为 `QuoteAlert`（`code`、`kind`、`price`、`pct`、`limit_times`、`time`）。
- 前端 `/monitor` 新增「打板看板」区块，三列展示命中标的（涨幅>8% / 开盘封板 / 连板），实时追加、去重、显示时间。
- 现有 mock 信号区块保持不动。
- 范围仅到三列命中列表 + 实时追加，不做复杂图表（YAGNI）。

## 7. 测试策略（TDD，≥80%）

- **单元**：三条件 + 去重逻辑（构造 `QuoteTick` 断言命中/不命中/只报一次）；`code→ts_code` 映射；CSV 行解析。
- **集成**：`CsvReplayQuoteSource` 读小 fixture CSV（从真实 20260909 导出裁剪，含命中样本）→ 引擎 → 断言 alert 集合。
- **实时源**：`LiveJsonQuoteSource` 用内存流喂 JSON Lines（含 order 双 type 坑）验证只取 tick、解析正确。
- fixture CSV 进 git（`service/tests/fixtures/quote_ticks_sample.csv`），CI 可跑、不依赖 `/srv/quote`。

## 8. 迁移路线（后续，不在本次范围）

日内高速行情压力部分（如逐笔 order 的高频计算）后续迁移到 Rust：`qsg-aggregation` 已有原生 `quotedb` crate 可直读 MDBX，`QuoteConditionEngine` 的纯逻辑可移植为 Rust 信号，通过 signal-code-spec 契约输出给 service。本次 Python 实现保持该接缝干净。

## 9. 环境依赖

- Tushare token：`~/.tushare_token`（`TOKEN=xxxx`）。连板判定需要。
- `/srv/quote/bin/quote_export`、`quote_query`：开发期导出/校验用。

# 剩余待办清单（2026-09-16）

> 来源：`docs/design/board/board-contract.md` 落地收尾审计。
> 分组：A 契约 §5 未落地（跨仓库 / 里程碑 / 业务）｜B 本仓库可立即做｜C 既有失败测试（与看板无关）｜D 工程卫生。
> 优先级建议：B3 → C1 → B4 → A1/A2（同批发布）→ 其余。

---

## A. 契约 §5：需其它里程碑 / 跨仓库

### A1 首触时间（阻塞：qsg-aggregation）
- 现象：`stock_status` 只覆盖产生过封板/炸板/回封事件的标的（`SealSignal` 只在状态边沿 emit），
  「曾触板但从未封板」的时间列为 null，历史日期连快照都没有、整只取不到（`翘板模式04` 几乎整表如此）。
- 动作：`quote-ingest`/`seal-signal` 在首触边沿（`is_touched && first_touch_time == 0`）额外 emit 一条事件
  （建议 `event_code = 4.0`，字段同封板事件）；Python 侧 `persist_signals` 只 UPSERT `stock_status`
  （写 `first_touch_time`，不改 `is_sealed` / `seal_state`，不追加 `seal_event`）。
- 验收：时间列不再有 §3「已知覆盖缺口」；契约 §3 缺口段 + §5 该条一并删除。

### A2 聚合层 `pre_close <= 0` 仍下发 `pct_chg = 0.0`（阻塞：qsg-aggregation）
- 现象：昨收不可用时看板把「不可计算」显示成平盘 `0.00%`（`seal-signal/src/lib.rs`）。
- 动作：聚合层在昨收不可用时**不下发**该字段（可与 A1 同批发布）。

### A3 `score` / `seal_prob` 无产出方（阻塞：M9）
- 现象：看板两列恒 `null`（显示 `-`）。产出方是策略计算任务，按 `strategy_id = 表 id` 精确匹配。
- 动作：M9 打板领域策略库产出打分 → 策略输出端点 → `persist_strategy_scores` → `immutable.db.strategy_score`。

### A4 策略输出端点网络路由未接（阻塞：M4）
- 现象：`persistence/persist_strategy.py` 已提供落库入口，但没有接收策略输出记录的 HTTP 路由，端到端未通。
- 动作：按 CONTEXT.md「消费契约层」输出方向接端点 + 校验。

### A5 `consecutive_board` 暂由 `daily_limit` 同源代写（阻塞：M9）
- 现象：`persist_bootstrap.persist_daily_limit` 顺手写 `consecutive_board`（`stage = 昨日N板`）。
- 动作：M9 交给策略计算任务接管进板阶段。

### A6 历史日期 `daily_limit` 回补
- 现象：从未经过落库点的日期 `daily_limit` 为空 → 连板/首板分组退化成「一律按首板」。
- 动作：需要时用 `persist_daily_limit(rows, trade_date)` 回补；建议补一个一次性脚本（`scripts/`，输入交易日列表）。

### A7 业务口径待确认（确认后只改常量 / 映射）
- `groups.CAPACITY_FLOAT_MV`（默认 50 亿）/ `BOARD_CAPACITY_AMOUNT`（默认 5 亿）阈值。
- `容量模式02` 是否要求「有板」（当前口径不要求）。
- `翘板模式04`「炸板回落」vs「跌停撬板」口径。
- 组级指标 `emotion` / `position` 仍恒 `null`（旧实现用组内平均涨幅冒充，已移除）。
- 组级「高开低收」口径已定且**已实现**（组内等权平均的四价相对昨收百分比：`open_pct` / `high_pct` / `low_pct` / `close_pct`，见契约 §2.2）：当日开/高/低取内存 tick 快照（`market_state.tick_cache`），历史回落 `stock_status`；“收”取行内「最新价」列。

---

## B. 本仓库可立即做

### B1 `rows[].hidden` 没有产出方
- 现象：恒 `false`，前端「隐藏记录」开关（`BoardToolbar` + `BoardTable` 过滤）筛不掉任何行。
- 动作：定屏蔽来源（策略打分 / 人工屏蔽表）并落库，同步契约 §2.2；或先下掉该开关避免误导客户。

### B2 实时刷新未接
- 现象：端到端是按需拉取（打开页面 / 切日期请求一次），无轮询、无 SSE。
- 动作：按 §2.2 刷新语义补轮询或 SSE，并同步契约 §2.2 / §5。

### B3 `float_mv` 只有内存来源，历史日期恒 null（契约未记此坑）
- 现象：`sources.load_float_mv()` 只读 `sector_engine.hist_cache.data`（盘前内存构建）。
  历史 `?date=` 查询若未经过该日盘前构建，`float_mv` 为空；历史日期 `amount` 也为 null（快照仅当日），
  于是 `容量模式02` 的「流值 ≥ 50 亿 或 成交额 ≥ 5 亿」两条全落空 →**历史查询该表为空**。
- 动作：把 `daily_basic.circ_mv` 按交易日落库（`immutable.db` 或日频 Parquet），`load_float_mv` 改为读库 + 内存降级；
  契约 §2 #10 / §3 / §5 补记该限制。

### B4 `pending_vol_spread` 存在两套口径
- 两处实现不一致：
  - `app/market/snapshot.py:128`：`(bid_v1 + bid_v2) - (ask_v1 + ask_v2)`，但同文件 `:47` 注释仍写「bid_v2 - ask_v2」。
  - `app/market/router.py:505`：`bid_v2 - ask_v2`。
- 动作：业务确认口径后统一两处实现 + 修注释，并同步 `tests/test_auction_pending_spread.py`（C 组 3 个失败即由此而来）。

---

## C. 既有失败测试（14 个，与看板改动无关；已在 `ed94f3a` 上复现同样失败）

### C1 行情源 CSV → MDBX 迁移后测试未同步（10 个）
- `tests/test_quote_startup.py`（3）：`QuoteControl._build_source` 现返回 3 元组（`QuoteSource, str, str`），测试仍按 2 元组解包；
  无 CSV 环境下 `start_initial()` 现在建 `MdbxQuoteSource`，测试仍断言 `LiveJsonQuoteSource`。
- `tests/test_quote_control.py`（5）：`list_replay_dates` 改为只认 `<date>/mdbx.dat`（测试造的 `limit_tick.csv` 目录扫不到）；
  `resolve_replay_csv` 现返回 `(path, data_type)` 元组（测试取 `.name`）；回放路径走 `MDBX_ROOT`（`/srv/quote/data`），测试写在 `tmp_path`。
- `tests/test_quote_mode_route.py`（2）：同根因 —— `POST /quote/mode` 切 replay 失败（目录不存在）仍返回 200，
  测试期望切换成功（`state.mode == "replay"`）/ 非法日期返回 400。
- 动作：按 MDBX 数据源契约重写这三组测试；顺带定清楚 `/quote/mode` 的错误语义（失败返 200 还是 4xx）。

### C2 竞价时段聚合规则变更后测试未同步（1 个）
- `tests/test_bar_aggregator.py::test_auction_period`：断言首根 bar 时间 ∈ {09:15, 09:25, 09:30}，
  实际按真实分钟分桶得到 `09:20:00`。
- 动作：确认「竞价 tick 是否强制并入一根 bar」的口径，再决定改测试还是改实现。

---

## D. 工程卫生

### D1 看板改动尚未提交
- 9 个修改文件 + 新增 `docs/design/`、`service/app/board/`、`service/app/persistence/persist_bootstrap.py`、
  `persist_strategy.py`、`frontend/app/board/`、`frontend/components/board/`、`frontend/lib/boardTypes.ts`、
  `frontend/lib/useBoardPanels.ts`、5 个测试文件。
- 动作：建议按后端 / 前端拆两次提交。

### D2 `service/data/immutable.db` 是未跟踪的运行时产物
- `.gitignore` 未覆盖（仓库里 `service/data/` 只跟踪 `tushare.db`），容易被 `git add -A` 带进仓库。
- 动作：加 gitignore 规则或删除该文件。

### D3 `service/app/quote/csv_replay.py.broken` 是被跟踪的坏文件残留
- 与同目录 `csv_replay.py` 并列存在。
- 动作：确认 CSV 回放路径是否已废弃；废弃则删除该文件。

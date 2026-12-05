# `quote-ingest` 收敛计划（两阶段）

> **约束（2026-12-01 决策）**：seal（封板判定/信号）与全市场快照**不并入 `qsg-signal-live`**。
> 后者只负责因子链（MDBX → 归并/timer → 因子 `.so` → `qsg_factors*` 段）。
> 因此本计划的目标不再是「删掉 `quote-ingest`」，而是把它收敛成**单一职责的行情快照/封板写入进程**。
>
> 背景：`quote-ingest` 是 `/dev/shm/*_snapshot`（全市场快照）的唯一写入方，而快照是看板、
> `/market/*`、`/quote/*`、`pkl84` 日线块的实时源；快照里的封板字段目前由
> `libseal_signal.so` 驱动。

## 依赖事实（动手前必须知道）

- `crates/market-ingest`（`qsg-signal-live` 的库）依赖 `quote_ingest::convert` 与
  `quote_ingest::order_convert`（`market-ingest/src/pipeline.rs:35`）→ 删 crate 前要先搬家。
- 快照槽布局（`snapshot_store.rs`）：`layout_version = 2`，只有
  `is_sealed / seal_state / seal_amount / is_one_word / first_seal_time_ns`，
  **没有 `first_touch_time`、没有 `zhaban_count`**。
- 这两个字段的消费者：
  - 看板「时间」列 = `stock_status.first_seal_time / first_touch_time`（`board/columns.py:61`）；
  - 触板判定 `is_touched`、翘板模式（`board/groups.py:47`：`is_touched and not is_sealed`）；
  - `seal_state` 文案「炸板×N / 回封(炸N次)」。
- `kline_bar` 的读者只剩 `board/prev_pool.py` 三处回退（日历 / D-1 close / next_day_price），
  且回退顺序是 `stored → daily(Tushare) → kline`，kline 是最后一档。
- 进程职责边界（决策）：`quote-ingest` = 行情摄入 + 快照 + 封板；
  `qsg-signal-live` = 因子链。两者只通过共享内存段交互，不共享进程。

---

## Step 1：只砍 K 线（低风险，可独立回滚）

目标：`kline_bar` 停止写入、`kline-signal` crate 删除；**seal 信号与 `stock_status` 原样保留**。

### 1.1 Rust（`qsg-aggregation`）

- [ ] 删 `crates/kline-signal/`（`kline_1min` 的唯一产出方）
- [ ] 删 `crates/quote-ingest/src/bar_aggregator.rs` + `crates/quote-ingest/tests/bar_aggregator.rs`
      （死代码：pipeline/so_loader 均未引用）
- [ ] `crates/quote-ingest/src/lib.rs` 去掉 `pub mod bar_aggregator;`
- [ ] `crates/quote-ingest/tests/so_loader_test.rs`：改用 `libseal_signal.so`（kline `.so` 已删）
- [ ] 保留：`so_loader.rs` / `engine.rs` / `pipeline.rs` / `snapshot_store.rs` /
      `convert.rs` / `order_convert.rs`（seal 与 market-ingest 仍依赖）

### 1.2 Python（`service/`）

- [ ] `app/persistence/persist_signals.py`：删 `kline_1min` 分支与 `persist_kline` 参数
- [ ] `app/quote/signal_ingest.py`：删 `QSG_PERSIST_KLINE`、`_resolve_persist_kline`、
      `_persist_kline` 及其 2 处传参
- [ ] `app/board/prev_pool.py`：删 `_last_bars` / `_kline_metrics` / `_bars_cache` /
      `_fallback_enabled`（`PREV_POOL_KL_FALLBACK`）；`prev_trade_date` 去掉 `kline_bar` 回退；
      回退链改为 `stored → daily → None`
- [ ] `app/persistence/schema.py`：`kline_bar` 表保留（历史行仍可读），标 `deprecated`
- [ ] `service/.env.example`：删 `QSG_PERSIST_KLINE` / `PREV_POOL_KL_FALLBACK`，
      `QUOTE_INGEST_SIGNALS` 示例只剩 seal
- [ ] `service/.env.dev`：`QUOTE_INGEST_SIGNALS` 只保留 `libseal_signal.so`
- [ ] `scripts/build-aggregation.sh`：删 `libkline_signal.so` 的构建产物行
- [ ] 测试：`tests/test_persist_signals.py` 的 K 线用例、
      `tests/test_board_prev_pool.py` 的 kline 回退用例

### 1.3 验收

```bash
cargo test                    # qsg-aggregation
cd service && .venv/bin/python -m pytest tests -q
# 跑一个交易日 live/回放：
# 1) kline_bar 当日新增行数 = 0
# 2) 看板「昨日池今日」列正常（source=stored → daily 兜底）
# 3) /dev/shm/qsg_agg_step1 帧数明显下降（只剩 seal 事件）
```

回滚：把 `libkline_signal.so` 加回 `QUOTE_INGEST_SIGNALS` 并恢复 `persist_kline` 分支即可（表结构未动）。

---

## Step 2：`quote-ingest` 收敛为「行情快照/封板写入」专用进程

> **不并入 `qsg-signal-live`**。`qsg-signal-live` 继续只做因子链，本次不动它。

目标形态：

```
qsg-aggregation/target/release/
├── quote-ingest        # （可选改名 snapshot-ingest）MDBX tick 直读 → 全市场快照段 + 封板字段
├── qsg-signal-live     # 因子链（不变）
└── market-ingest       # tick/order 批次流（因子链的库/子进程协议，不变）
```

`quote-ingest` 保留的职责：
- 逐 tick 更新 `*_snapshot` 段（`MarketSnapshotStore`，现状已如此）；
- 封板判定写入快照槽（来源二选一，见 2.1）；
- 输出 seal 事件到 `qsg_agg_step1` 段 → Python `persist_signals` → `stock_status`（现状已如此）。

### 2.1 已定：封板判定内置进 `quote-ingest`（去掉 `libseal_signal.so`）

> 决策（2026-12-01）：`libseal_signal.so` 只被 `quote-ingest` 一个进程加载（`--signal`），
> 没有其它消费者；因此把状态机内置进 `quote-ingest`，删除 `seal-signal` crate 与 `.so`。
> 二进制**不改名**，继续叫 `quote-ingest`。

实现要点（原封不动搬 `seal-signal` 的语义）：

- 每 symbol 一份状态机（`Normal / FirstSeal / Zhaban / ReSeal` 边沿检测）；
- 只对连续竞价时段（09:30–11:30、13:00–14:57）推进；09:15–09:25 / 14:57–15:00 不记首封/首触；
- `.SH` 挂单量 100x 修正；`is_sealed = price >= upper_limit && bid_v1 > 0`；
- `seal_amount = bid_p1 * bid_v1`（仅封板时）；`is_one_word = open >= upper_limit`；
- 输出与原来完全一致的 `SignalData`（`name="seal"`，event_code 1/2/3，含 `first_touch_time` /
  `zhaban_count` / `is_one_word` 等字段）→ 写 `qsg_agg_step1` 段，Python 侧零改动；
- 同时把封板字段写进快照槽（见 2.2 的布局 v3）。

### 2.1b 原两个选项（保留备查，已选 B）

- **选项 A（最小改动）**：继续用 `libseal_signal.so` 驱动 `update_snapshot_seal` 与 seal 事件。
  Step 2 几乎没有代码改动，只做文档与命名收敛；`seal-signal` crate、`so_loader`、`engine`、
  `ShmSignalReader`、`persist_signals`、`apply_signals`、`stock_status` **全部保留**。
- **选项 B（去掉 .so，少一层动态加载）**：在 `quote-ingest` 内内置封板状态机（每 symbol），
  替掉 `libseal_signal.so`：
  ```text
  is_sealed      = price >= upper_limit && bid_v1 > 0
  seal_amount    = bid_p1 * bid_v1（仅封板时非 0）
  is_one_word    = open >= upper_limit
  first_touch_ns = 首次 price >= upper_limit
  first_seal_ns  = 首次 is_sealed
  zhaban_count   = 封板 → 开板 的边沿计数
  seal_state     = 首封 / 炸板×N / 回封(炸N次)      # 文案与 signal_update.py 对齐
  ```
  - 快照布局 **v2 → v3**：新增 `OFF_FIRST_TOUCH_TIME_NS`、`OFF_ZHABAN_COUNT`
  - 同步：`service/app/persistence/snapshot_reader.py`（兼容 v2/v3）、
    `service/app/score/pkl84/daily_block.py`（版本阈值 2 → 3）
  - 然后可删 `crates/seal-signal/`、`so_loader.rs`、`engine.rs`（若不再加载任何 .so）
  - 注意：seal 事件仍需写回 `qsg_agg_step1` 供 Python 落 `stock_status`，
    或者把 `stock_status` 的读者切到快照段 v3（工作量更大，见下）

### 2.2 可选：是否把 `stock_status` 的读者切到快照段

若选 B 且希望彻底停掉 `qsg_agg_step1` 段，需要把这些读者改成读快照段：
`board/sources.load_seal_status`、`board/_snapshot_common` 封板率、
`market/router._load_stock_status` 与详情字段；随后删 `ShmSignalReader` / `persist_signals` /
`apply_signals`，并停写 `seal_event` / `stock_status`（`kline_bar` 已在 Step 1 停写）。
**不做这一步也可以**：seal 事件链继续存在，只是不再有 K 线。

### 2.3 命名（已定）

- **不改名**，继续用 `quote-ingest`（`QUOTE_INGEST_BIN` / 进程名 / 脚本均不改）。

### 2.4 已知代价（记录，不在本次优化）

- `quote-ingest` 与 `qsg-signal-live` **各扫一遍 MDBX tick**（当前 tick 量约 450 万/日）。
  这是「职责隔离」换来的代价；后续若要省，可让 factor-live 把 tick 流写到共享内存供
  snapshot 进程消费（会引入新契约，本次不做）。

### 2.5 验收

```bash
# 1) 快照逐槽 dump 对比（改造前后）：price/pct/amount/OHLC/十档/
#    is_sealed/seal_state/seal_amount/is_one_word/first_seal_time(+first_touch_time/zhaban_count 若选 B)
# 2) ls /dev/shm：*_snapshot 仍在；qsg_factors* 不受影响
# 3) 看板封板率/时间列/翘板模式、/market 一字板与封单排行、pkl84 日线块 全部正常
# 4) qsg-signal-live 未改动（同版本二进制可直接替换）
```

回滚：选 B 时涉及段布局（v3），Rust/Python 必须同版本发布；灰度可先让
`quote-ingest` 写新段名（`--segment` 指定），Python 侧 `MARKET_SNAPSHOT_SEGMENT` 指过去，
新旧并行一段。

---

## 执行记录

### Step 1（2026-12-01 完成）

Rust（`qsg-aggregation`）：

- 删除 `crates/kline-signal/`（整 crate）
- 删除 `crates/quote-ingest/src/bar_aggregator.rs` + `crates/quote-ingest/tests/bar_aggregator.rs`（死代码）
- `quote-ingest/src/lib.rs` 去掉 `pub mod bar_aggregator`，头注释标注 K 线停用
- `quote-ingest/tests/so_loader_test.rs` 改为验证 `libseal_signal.so`（首封/炸板边沿）
- `cargo test -p quote-ingest --tests --release` ✅；`cargo check --workspace --all-targets` ✅

Python（`Qsg_Monitor/service`）：

- `persist_signals.py`：只处理 `seal`，返回 `{seal: n}`；删 `kline_1min` 分支与 `persist_kline` 参数
- `signal_ingest.py`：删 `QSG_PERSIST_KLINE` / `_resolve_persist_kline` / `_persist_kline`；
  `QUOTE_INGEST_SIGNALS` 默认值只剩 seal
- `board/prev_pool.py`：删 `_last_bars` / `_kline_metrics` / `_bars_cache` / `_fallback_enabled`；
  `prev_trade_date` 去掉 kline 回退；回退链改为 `stored → daily → None`
- `persistence/schema.py`：`kline_bar` 标注「历史保留、停止写入」
- `service/.env.example` / `service/.env.dev` / `scripts/build-aggregation.sh` 同步
- 测试：`test_persist_signals.py` 删 K 线用例；`test_board_prev_pool.py` 的 kline 回退用例改为 daily 回退

验收结果：`pytest tests` 与改动前基线对比 **无新增失败**（基线 29 failed / 1122 passed；
改动后 28 failed / 1134 passed，少的那条是被删除的 K 线用例）。已知存量失败（与本次无关）：
`test_price_alignment`(4)、`test_board_close_block`(1)、`test_mdbx_data_gate`(3)、
`test_quote_control`(4)、`test_quote_mode_route`(2)、`test_quote_startup`(3)、
`test_factor_store`/`test_scoring_contracts`（因子目录仍写 8 支）、`test_persist_signals::test_missing_fields_are_written_as_null`（seal 缺失字段被写成 0.0）。

运维注意：服务进程需要重启才会用新的 `QUOTE_INGEST_SIGNALS`（不再加载 `libkline_signal.so`）；
`target/release/libkline_signal.so` 旧产物可以手动删除。

### Step 2.5（2026-12-01）：进程先不启动

- Python 侧新增 `QUOTE_INGEST_AUTOSTART`（默认 1）；**当前 `service/.env.dev` 设为 0**：
  服务启动时不再拉起 `quote-ingest`，代码全部保留（可随时改回 1）。
- `MarketSnapshotStore` **留在 `crates/quote-ingest/src/snapshot_store.rs`**（曾试过迁成独立
  crate，按需求已挪回；槽表布局维持 v3）。
- 待定：**谁来写快照段**。当前选 0 后没有任何进程创建 `*_snapshot`，受影响范围：
  看板 6 张表、`/market/*`、`/quote/*` 快照接口、`runner/multi` 池外候选、
  `runner/close_watcher`、`pkl84` 日线块。

### Step 2（2026-12-01 完成；约束：seal 与快照**不进** `qsg-signal-live`）

Rust（`qsg-aggregation`）：
- 新增 `quote-ingest/src/seal_state.rs`：内置封板状态机（首封/炸板/回封 + 首触/首封时间 +
  炸板次数 + 一字板；非连续竞价不推进、不写快照），7 个单元测试
- `pipeline.rs`：去掉 `.so` 工厂与 `StreamingEngine`，改为 per-symbol `SealSignal`；
  每条连续竞价 tick 同步封板字段到快照，边沿写 `seal` 信号到 `qsg_agg_step1`
- `snapshot_store.rs`：布局 **v2 → v3**，新增 `OFF_FIRST_TOUCH_TIME_NS=210`、
  `OFF_ZHABAN_COUNT=218`（槽仍 256B），`update_seal()` 增参
- `main.rs`：删除 `--signal` 参数与校验；`lib.rs` 删 `engine`/`so_loader`
- 删除 `crates/seal-signal/`、`so_loader.rs`、`engine.rs`、`tests/{so_loader,engine}.rs`；
  `Cargo.toml` 去掉 `signal` / `libloading`
- `cargo test -p quote-ingest --release` ✅（9 lib + 4 convert + 3 mdbx + 10 order_convert）；
  `cargo check --workspace --all-targets` ✅；release 二进制已重建

Python（`Qsg_Monitor/service`）：
- `persistence/snapshot_reader.py`：解析 v3 的 `first_touch_time` / `zhaban_count`
  （`has_seal_state()`，numpy 与逐槽两条路径）
- `score/pkl84/daily_block.py`：布局版本阈值 2 → 3
- `quote/signal_ingest.py`：删 `QUOTE_INGEST_SIGNALS` / `_signals` / `--signal` 传参
- `.env.example` / `.env.dev` / `scripts/build-aggregation.sh`：去掉信号 `.so`
- 旧产物 `target/release/libkline_signal.so`、`libseal_signal.so` 已删

验收结果：`pytest tests` 与 Step 1 后一致（28 failed / 1134 passed，均为存量失败）；
seal 事件 `SignalData` 字段与旧 `.so` 完全一致，Python `persist_signals` / `stock_status` 零改动。

已定：
- 封板判定 **内置进 `quote-ingest`**，删除 `crates/seal-signal` 与 `libseal_signal.so`；
- 快照布局 **v2 → v3**（新增 `first_touch_ns`、`zhaban_count`）；
- 二进制**不改名**；
- seal 事件仍写 `qsg_agg_step1` → `persist_signals` → `stock_status` **保持不变**
  （即 2.2 的「读者切到快照段」本次**不做**）。

### Step 3（2026-12-04 完成）：Python 侧彻底移除 quote-ingest

`service/app/quote/signal_ingest.py`（-368 行）：

- 删除环境变量 `QUOTE_INGEST_BIN / SEGMENT / AUTOSTART / CURSOR_DIR / POLL`
- 删除方法 `_binary_ready` / `_build_cmd` / `_resolve_start` / `_spawn_quote_ingest` /
  `_poll_quote_ingest` / `_drain_quote_ingest_once` / `_maybe_restart_quote_ingest`
- 删除 `ShmSignalReader`（`qsg_agg_step1`）读端、`apply_signals` / `persist_signals` 调用、
  `_proc*` 监督状态（stderr 尾/退避预算/正常退出标记）
- `running` → 任一因子宿主在跑；`degraded` → 主链/第二链降级原因汇总（`/quote/mode` 字段名不变）
- 门闩等待条件改为「有因子链静态可用」；`_launch` / `_poll_loop` / `stop` / `pause` / `resume`
  只处理因子宿主

配套：

- `service/.env.dev` / `.env.example`：删 `QUOTE_INGEST_*`；轮询间隔改 `QSG_SIGNAL_POLL`
- `scripts/replay-audit-20261203.sh`：不再手动拉起 quote-ingest（宿主由后端 supervisor
  拉起并从第一条读 MDBX）；监控改用后端日志的 `进度 tick_hwm=`，宿主退出即收尾；
  `SPEED` 只作为 `/quote/mode` 的 tick 还原倍率
- `scripts/build-aggregation.sh` / `restart-dev-cron.sh` / `cleanup-shm-segments.sh` /
  `tools/install_cron.sh`：去掉 quote-ingest 产物与进程匹配
- 测试：删 4 个 `test_link1_*`（`test_mdbx_data_gate`）与 `_resolve_start`/`_build_cmd`
  用例（`test_signal_ingest`），`_mark_unavailable_links` 断言改因子链口径

验收：`pytest service/tests` → 1183 passed / 25 failed（基线 1188/26，少掉的 6 条正是被删用例）；
新起后端（`QSG_SIGNAL_LIVE_PRIMARY=0` 冒烟）`/health` 200、`/quote/mode` 正常、无 quote-ingest 进程。

**Step 3b（2026-12-04 同日）**：连「读 quote-ingest 输出段」的代码一并删除 ——
`app/persistence/shm_reader.py`、`app/persistence/persist_signals.py`、
`app/market/signal_update.py` 及其单测（`test_persist_signals.py`、`test_signal_update.py`）。
影响：`stock_status` / `seal_event` 表彻底停写（此前已因 `QUOTE_INGEST_AUTOSTART=0` 为 0 行）；
表结构保留，历史行仍可读。验收：`pytest service/tests` → 1176 passed / 24 failed（无新增失败）。

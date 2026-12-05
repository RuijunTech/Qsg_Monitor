# quote_live ⊕ qsg-signal-live：tick 流并入因子宿主（单进程单次读）

**状态**：方案待批（2026-12-01），评审通过后实施
**性质**：决策记录 + 迁移任务分解。
**取代**：`quote_live` 作为独立进程（`service/rust/quote_live.rs` 验收后删除）
**关联**：
- `qsg-aggregation/docs/plan_factor_chain_single_process.md`（上一个合并，本方案沿用其形态）
- `Qsg_Monitor/docs/plan_remove_quote_ingest.md`（quote-ingest 退役；其 seal/快照也应落到本方案的同一读线程，不得新增第三个读者）

---

## 1. 决策（2026-12-01）

| # | 议题 | 裁决 |
|---|---|---|
| 1 | 回放是否也合并 | **合并**：live/replay 一套逻辑，`quote_live` 代码后续删除 |
| 2 | live 重启后看板是否允许全天快进重放 | **允许**：不续 tick 游标，从 RecvIdx=1 起；性能问题后续验证 |
| 3 | tick 出口协议 | **沿用现有 JSONL**（字段、精度、单位逐字节不变），走宿主 **stdout**；tracing 仍走 stderr |
| 4 | 回放配速/暂停/快进的归属 | **仍在 Python**：宿主回放时 `--speed 0`（不配速），管道背压即节流；pause = SIGSTOP/SIGCONT + Python 停读；seek = Python 不 sleep 全速排空 |

---

## 2. 现状与浪费

当前 live 有两个 Rust 进程各自扫同一份 MDBX：

| 进程 | 读什么 | 产出 | 代码 |
|---|---|---|---|
| `quote_live` | tick 表（RecvIdx 顺序） | stdout JSONL → `MdbxQuoteSource` → 看板/报警/题材 | `service/rust/quote_live.rs` |
| `qsg-signal-live(11)` | tick + order 归并 | `/dev/shm/qsg_factors_live_step1` | `qsg-aggregation/crates/factor-live` |

`qsg-signal-live(8)` 暂不启动（其信号集与 11 支同源同序，后续按同一机制挂第二组信号即可）。

量级（2026-12-01）：`mdbx.dat` 78 GB，tick 22.4M 条、order 413M 条。合并后 tick 只读一遍，
`read_bytes` 预期接近腰斩。

另外两个待办（本方案预留接口，不在本期实现）：
- quote-ingest 退役后，seal 事件序列 + 全市场快照需要写方 → 应挂在本文的同一读线程/tick 回调上；
- `qsg-signal-live(8)` 恢复时，按 `plan_factor_chain_single_process.md` 的 fanout 方式挂第二组信号。

---

## 3. 目标形态

```
/srv/quote/data/<DATE>/mdbx.dat
        │  （唯一读者，读线程跑 market-ingest 读纪律）
        ▼
qsg-signal-live（单进程）
  ├─ on_raw_tick（新增） ──► stdout JSONL  ──pipe/背压──► Python MdbxQuoteSource 替代品
  │                            （字段与 quote_live 完全一致）        │
  │                                                                  ▼
  │                                                        QuoteControl → 看板/报警/题材
  ├─ on_ticks/on_orders ──► merger/timer ──► 11 支 .so ──► /dev/shm/qsg_factors_live_step1
  └─ （预留）seal 状态机 + 快照 v3 ──► /dev/shm/qsg_agg_step1 + ..._snapshot
```

- 一条读线程，ordinal 顺序 = 今天的 `quote_live`（RecvIdx 递增），保证 tick 流不变。
- 因子侧沿用现有 merger/engine/sink，一行不改。
- Python 侧只剩一个进程要管：`SignalIngestManager` 独占 spawn/门闩/退避；`QuoteControl` 变成订阅者。

---

## 4. Rust 改动（qsg-aggregation）

### R1 · `market-ingest` 暴露原始 tick 回调

`crates/market-ingest/src/sink.rs`：

```rust
pub trait BatchSink {
    fn on_ticks(&mut self, batch: TickBatch) -> Result<(), String>;
    fn on_orders(&mut self, batch: OrderBatch) -> Result<(), String>;
    fn on_silent(&mut self, tick_hwm: i64, order_hwm: i64);
    /// 新增：原始 tick（未转换、未改单位）+ 其 MDBX RecvIdx。默认空实现。
    fn on_raw_tick(&mut self, _recv: u64, _raw: &StockTickData) -> Result<(), String> {
        Ok(())
    }
}
```

`crates/market-ingest/src/pipeline.rs`（`pipeline.rs:206` 循环内、`--symbols` 过滤之后）调用
`on_raw_tick(recv, &raw)`。

要点：
- 用 **raw `StockTickData`** 而非转换后的 `Tick`：`quote_live` 的 JSON 里 `acc_turover` 是元、
  `time` 是 `fmt_exch_time` 口径，转换层会改单位（`tick.turnover /= 10000`），不能用。
- 调用点在 `--symbols` 过滤之后：`--symbols` 同时作用于 tick 出口（调试语义一致）。
- 回调返回 Err 时按读纪律的既有错误路径退出（等价于 quote_live 的 `exit(0/1)`）。

### R2 · 抽出 `tick_to_json`

把 `service/rust/quote_live.rs::tick_to_json` 原样搬到 qsg-aggregation（建议
`crates/market-ingest/src/tick_json.rs`，或 factor-live lib 内），不改格式：

- 字段顺序、`{:.4}`、`bid_v*/ask_v*` 原始 i32、`ask_orders/bid_orders/send_idx/recv_idx` 全保留；
- 加单测：固定一条 `StockTickData` → 断言完整 JSON 字符串（防止后续误改）。

### R3 · `factor-live` 新 CLI 与出口

| 参数 | 默认 | 说明 |
|---|---|---|
| `--tick-out` | off | 打开 stdout tick JSONL（`quote_live` 协议） |
| `--tick-out-start N` | = `--start-tick` | 只输出 `recv >= N` 的 tick；`0` = 从 1 |
| `--tick-out-max N` | 不限 | **调试**：输出 N 行后停止读取（对拍用，见 R4） |
| `--close-tick-time` | 同因子 | **同时作用于 tick 出口**：按 `raw.time` 丢弃 > cutoff 的 tick |

实现：`ChannelSink` 实现 `on_raw_tick`，用一个 `TickLineWriter`（stdout + `BufWriter`）：
- 每批 flush（与 `quote_live` 一致，保证实时性）；
- 写失败（EPIPE / 消费端退出）→ 整进程按正常退出处理（同 `quote_live`）；
- 该回调在读线程里执行，与 `push(Incoming)` 前后紧邻，保证顺序与 RecvIdx 一致。

### R4 · 对拍（验收门槛）

同一交易日、同一 `--start-tick`、无 close cutoff：

```bash
# 旧
service/bin/quote_live /srv/quote/data/20261201 --catchup --max 200000 > /tmp/old.jsonl
# 新
qsg-aggregation/target/release/qsg-signal-live --db-root /srv/quote/data --date 20261201 \
  --signal <11 支 .so> --segment /tmp/x.factors --catchup --speed 0 \
  --tick-out --tick-out-max 200000 > /tmp/new.jsonl
diff /tmp/old.jsonl /tmp/new.jsonl        # 必须为空
wc -l /tmp/old.jsonl /tmp/new.jsonl       # 200,000 条
```

**已执行（2026-12-01）**：`--tick-out-max 200000` vs `quote_live --max 200000`
→ `diff` 为空（200,000 行逐字节一致）；另用 service 的 `parse_mdbx_line`
回验 50,000 行，0 解析失败。

### R5 · 删除（对拍收口后单独提交）

- `service/rust/quote_live.rs`、`service/bin/quote_live`
- `scripts/restart-dev-cron.sh` 里的 `quote_live` 进程名正则
- `service/app/quote/mdbx_source.py` 里的 `QUOTE_LIVE_BIN`

---

## 5. Python 改动（Qsg_Monitor/service）

### P1 · `signal_ingest.py`：独占进程 + tick 订阅

- spawn 参数增加 `--tick-out`（live 与 replay 都加）、可选 `--tick-out-start`。
- **哪条链负责输出**：`QSG_TICK_CHAIN`（`auto` 默认 = 有第二因子链就用它，否则主链；
  也可显式 `primary` / `live`）。`auto` 在当前部署（只跑 11 支链）解析为 `live`。
- 队列容量 `QSG_TICK_QUEUE_MAX`（默认 20000 行）；满 = `await` 等待 → 管道背压。
- `QSG_TICK_RESUME=1` 时把 `MdbxCursorStore` 游标作为 `--tick-out-start` 传入（默认关
  = 决策 2 的全天快进）。
- `start(mode, date, speed, tick_out=True)`：`tick_out=False` 用于 CSV 回放等没有
  tick 订阅者的场景（否则 stdout 无人读会把宿主读线程堵住）。`main.py` 按
  `quote_control.state.data_type in ("live", "mdbx")` 决定。
- 新增 `_drain_stdout(proc)`：逐行读 stdout，投入 `self._tick_queue: asyncio.Queue(maxsize=Q)`；
  队列满时 `await queue.put()` 等待 → 天然背压（不需要额外信号）。
- 新增 `async def subscribe_ticks(self) -> AsyncIterator[bytes]`：单订阅者（QuoteControl）；
  进程退出/README EOF 时结束迭代。
- 门闩/退避只保留一套（今天 `mdbx_source.py:155-260` 那套删除）；`degraded` 仍表示宿主不可用。
- **订阅先于/晚于 spawn 都要安全**：`subscribe_ticks()` 内部先等 `_proc` 就绪（event），
  再开始 yield；进程被杀后返回 EOF（不抛异常）。

### P2 · `mdbx_source.py`：从"spawn 者"变"订阅者"

保留：`parse_mdbx_line`、`MdbxCursorStore`、`ReplayControl` 的 pace/pause/seek、
`MAX_GAP_SECONDS`、live 非交易日判定。

删除：`MdbxQuoteSource.stream()` / `MdbxReplaySource.stream()` 里的
`create_subprocess_exec` + `mdbx_gate` + `RetryBudget` + `_drain_stderr`；
改为从 `app_state.signal_ingest.subscribe_ticks()` 取行：

- `HostTickSource`（live）：解析 → 落游标 → yield；EOF 即流结束。
- `HostTickReplaySource`（replay）：解析 → `wait_if_paused` → `_pace` → `reached_seek` → yield；
  **配速逻辑原样不动**（宿主 `--speed 0` 不配速，节流来自管道背压）。

### P3 · `quote/control.py`

`_build_source()`（`quote/control.py:166`）改为返回上述订阅源；其余（`_run`、`pause`、`resume`、
`seek`、`_reset_cache`）不动。`router.py` 的切换顺序保持"先 signal_ingest、后 quote_control"。

### P4 · 起点语义

- live：默认从 1 开始（决策 2：看板全天快进重放）；`MdbxCursorStore` 仍持续落盘。
- 兜底开关 `QSG_TICK_RESUME=1`：把游标值作为 `--tick-out-start` 传入，恢复断点续读（后续性能验证用）。
- replay：从 1 开始（与今天 `quote_live --catchup` 一致）。

### P5 · 配置/脚本/测试

- `.env*`：新增 `QSG_TICK_CHAIN` / `QSG_TICK_QUEUE_MAX` / `QSG_TICK_RESUME` 说明；
  `QUOTE_LIVE_BIN` 在 R5 一并删除。
- `scripts/restart-dev-cron.sh`：进程清理正则去掉 `quote_live`（R5）。
- 测试：`service/tests/test_tick_feed.py`（订阅/背压/EOF/归属解析）；
  `test_mdbx_data_gate.py` 的 spawn 用例改为订阅语义；新增
  `market-ingest/tests/integration.rs::raw_tick_callback_carries_recv_and_raw_record`。

---

## 6. 回放语义对照（必须逐项等价）

| 能力 | 今天 | 合并后 |
|---|---|---|
| 配速 `--speed N` | Python 按 tick 时间差 sleep；`quote_live` 全速 | Python sleep 不变；宿主 `--speed 0`，管道背压限速 → 等效 |
| `--speed 0` 全速 | Python 不 sleep，全速消费 | 同左（**新增风险：宿主读线程被 tick 消费限速**，见 §7） |
| pause / resume | Python 停读 + SIGSTOP 两个 Rust 进程 | Python 停读 + SIGSTOP 一个进程 |
| seek | `seeking` 时 Python 不 sleep，管道排空加速 | 同左（宿主无自配速，可被排空） |
| `--catchup` 结束 | `quote_live` EOF → 流结束 | 宿主 EOF → stdout 关闭 → 流结束 |
| 定点 `QSG_CLOSE_TICK_TIME` | 只对因子链生效；tick 侧靠脚本 SIGSTOP | 宿主统一按 cutoff 过滤 tick 与事件并退出 → 两侧**同一个落点**（脚本的 SIGSTOP 兜底可后续删除） |
| 看板重启 | 从游标续读 | 从 1 全天快进（决策 2），已落盘游标保留 |

---

## 7. 风险（显式接受 / 后续验证）

1. **全速回放的吞吐**：tick JSON 序列化 + Python 消费会成为宿主读线程的节流阀，`--speed 0`
   回放的总耗时可能高于今天（因子链不再独立全速）。决策 2 已接受；落地后按
   `22.4M 条 / 用时` 记录基线。若不达标，两个备选（不改接口）：
   - tick 出口改 shm 环（写端只在环满且非 live 时阻塞）；
   - 独立 emitter 线程 + 有界队列（live 满则丢尾并计数告警，replay 满则阻塞）。
2. **单进程生死**：tick 出口写失败或订阅者断开会让整个宿主退出（今天两条独立）。
   Python 退避重启兜底；订阅者断开时先 drain 再退出，避免误判成 crash。
3. **全天快进的重放**：报警/题材/SSE 会重复触发（客户端收到重复提示）。本期只记录；
   后续加"追赶期静音"（快照 `market_time` 落后墙钟 > 5min 即判定追赶中，抑制推送）。
4. **读线程多一份 JSON 序列化**（峰值 ~5k 条/s）：若实测挤占因子读取，按 1 的备选加 emitter 线程。

---

## 8. 验收清单

- [ ] R4 stdout 逐行 diff 为空（22,383,551 行）
- [ ] live 跑 1 小时：看板/报警/题材与旧版一致；`/proc/<pid>/io` 的 `read_bytes` ≈ 单链
- [ ] `ls /dev/shm` 段集合不变（无新增段）
- [ ] replay：1x、`--speed 0`、pause/resume、seek、`--close-tick-time` 定点均正常
- [ ] kill -9 → 退避重启 → 看板全天快进追平（记录耗时）
- [ ] `cargo test` / `service/tests` 相关用例绿
- [ ] 删除 `quote_live` 后全链路再跑一天

---

## 9. 实施顺序与回滚

1. R1–R3（Rust）+ R4 对拍
2. P1–P3（Python 订阅化）+ live/replay 联调
3. P4/P5（起点开关、配置清理、测试）
4. R5 删除 `quote_live`（单独提交，其后跑一天验收）

**回滚**：按"保持一套逻辑"的决策，**不保留** `QSG_TICK_SOURCE=legacy` 分支——回滚 =
git revert 本次提交并重新部署旧 `quote_live`（二进制仍在 R5 之前保留）。Rust 侧
`--tick-out` 关闭即回到"只有因子链"的形态（不影响因子产出）。

---

## 10. 执行记录

### 2026-12-01：R1–R3 + P1–P4 落地（R5 待验收后执行）

Rust（`qsg-aggregation`）：

- `crates/market-ingest/src/tick_json.rs` 新增：`quote_live::tick_to_json` 原样搬入 + 字符串快照单测；
- `BatchSink` 新增默认方法 `on_raw_tick(recv, &StockTickData)`（`sink.rs`）；
  `pipeline.rs` 在 `--symbols` 过滤后、转换前调用；
- `factor-live`：`TickOutOptions` / `TickLineWriter`（`lib.rs`），`MdbxSource::start_with_tick_out`；
  CLI `--tick-out` / `--tick-out-start` / `--tick-out-max`（调试）；`--close-tick-time`
  同步作用于 tick 出口；
- 测试：`tick_json` 协议快照、`on_raw_tick` 携带 RecvIdx/符号过滤、起点/收盘截止过滤；
  `cargo test -p market-ingest -p factor-live` 全绿。

**R4 对拍已跑（含全天）**：`/srv/quote/data/20261201` 上

- 抽样：`quote_live --catchup --max 200000` vs `qsg-signal-live ... --tick-out --tick-out-max 200000`
  → `diff` 为空；`--tick-out-start 100` 首行 `recv_idx=100`；
- **全天**：`quote_live --catchup`（22:33→22:52，19 min）vs
  `qsg-signal-live … --catchup --speed 0 --tick-out`（22:34→22:42，约 8 min，单信号）
  → `cmp` **逐字节一致**，两侧均 22,383,551 行 / 9,739,167,340 B。
  合并后回放反而更快（MADV_SEQUENTIAL + 批读），性能担忧暂无数据支持。
- service 的 `parse_mdbx_line` 回验 50,000 行，0 失败。

Python（`Qsg_Monitor/service`）：

- `signal_ingest.py`：tick 出口归属（`QSG_TICK_CHAIN`）、有界队列
  （`QSG_TICK_QUEUE_MAX`）、`_drain_tick_stdout` / `subscribe_ticks` /
  `_reset_tick_feed`；`start(..., tick_out=)`；停止/换模式时结束旧订阅者；
- `mdbx_source.py`：删除 spawn/门闩/退避；`MdbxQuoteSource` / `MdbxReplaySource`
  改为订阅宿主 tick 流；游标落库、配速/pause/seek 原样保留；
- `control.py::_build_source`：订阅 `app_state.signal_ingest`；
  `main.py`：因子宿主按 QuoteControl 的模式/日期/倍速启动（CSV 回放不输出 tick）；
- 配置：`.env.example` / `.env.dev` 增加 `QSG_TICK_*` 说明；
- 测试：新增 `tests/test_tick_feed.py`（5 条）；`test_mdbx_data_gate.py` 的
  spawn 用例改为订阅语义。全量 `pytest tests`：27 failed / 1140 passed
  （均为既有存量失败，无新增失败）。

**待办**：
- R5 删除 `quote_live`（`service/rust/quote_live.rs`、`service/bin/quote_live`、
  `restart-dev-cron.sh` 正则、`QUOTE_LIVE_BIN`）；
- live/replay 手工联调（看板/报警/题材、pause/seek/`--close-tick-time` 定点）；
- 故障演练（kill -9 → 退避重启 → 全天快进追平，记录耗时）。

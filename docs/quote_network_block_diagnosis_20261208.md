# quote_server 行情阻塞诊断（2026-12-08）

> 结论先行：当天**没有出现分钟级的“逐条行情延迟”**；分钟级的现象来自**开盘 burst 在 10 Mbps 入口链路上的排队**，以及 `last_exch` 这个跨类别水位指标的误导。provider 应用、quote_server 写库线程、磁盘都不是瓶颈。
>
> 本文按“问题 → 观测 → 证据 → 排除 → 修正”的顺序记录全过程，包含中途被推翻的判断，便于复盘。

---

## 0. TL;DR

| 问题 | 结论 | 置信度 |
|---|---|---|
| provider 应用是否积压？ | 否。逐条 `local_time - 交易所时间` 只有 0.1–15s | 高（全量扫描） |
| quote_server 写库是否慢？ | 否。全程 CPU 18% of one core，磁盘 await 0.4–1.4ms | 高 |
| 磁盘是否慢？ | 否。写吞吐远低于 NVMe 能力，无 I/O 等待 | 高 |
| 是否是网络？ | 是。本机入口链路在开盘 32 分钟被压在 ~10 Mbps | 高 |
| 延迟有多长？ | 平均队列 ~3.2 分钟；`last_exch` 最老批次 ~9.7 分钟 | 中（队列模型估算） |
| 4 小时 10 Mbps vs 73 GB DB 矛盾吗？ | 不矛盾。线路只满 32 分钟，DB 是解压后的定长记录 + MDBX 开销 | 高 |

**根因：本机公网入口带宽 ~10 Mbps，开盘 burst 需求是容量的 3.5 倍，连续 8–10 分钟高于容量，队列累积到几分钟。**

---

## 1. 背景与问题

- 数据链路：`provider → quote_server:51522 → MDBX /srv/quote/data/<date>/`，另有 `51567` JSON 转发。
- 现象：早盘行情“阻塞”，怀疑是 provider 慢、quote_server 写库慢、磁盘慢，或“其他原因”。
- 约束：`quote_server` 源码不可改；只能从日志、`/proc`、`ss`、MDBX 做外部观测。
- 目标：区分 **原始行情慢 / 本机写库慢 / 其他原因**，并给出可复现的证据。

---

## 2. 链路与观测点

```
provider ──TCP 51522──► [本机内核 socket] ──► quote_server 接收/解析
                                                      │
                                       ┌──────────────┴──────────────┐
                                       ▼                             ▼
                              DbWriter（append → JSON 转发 → flush）  MDBX /srv/quote/data
                                       │
                                       ▼
                                  51567 JSON
```

四个观测点（都不需要 root）：

| 点 | 采什么 | 数据来源 | 能说明 |
|---|---|---|---|
| ① 线路 | `bytes_received`、Recv-Q、Retr、ooo、RTT | `ss -tin` | 数据到本机的速率与 TCP 健康度 |
| ② 进程 | 每线程 CPU ticks | `/proc/<pid>/task/*/stat` | quote_server 是否 CPU 打满 |
| ③ 写库 | `stored`、`last_exch` | `quote_server_data_<date>.log` | 落库水位（**注意：不是逐条延迟**） |
| ④ 磁盘 | 写字节、util、await | `/proc/diskstats` | 磁盘是否饱和 |

辅助：`/proc/net/tcp`（JSON 客户端数、Recv-Q）、`quote_server_<date>.log`（错误/丢弃计数）。

---

## 3. 采样工具与数据落盘

工具：`Qsg_Monitor/tools/quote_block_probe.py`

```bash
# 记录（1 秒一条 JSONL；不连 51567，避免给写库线程增加 JSON 序列化成本）
python3 tools/quote_block_probe.py --until 10:30

# 事后分析（分钟级汇总 + 判定）
python3 tools/quote_block_probe.py --report logs/quote-block/quote-block-20261208.jsonl
```

产出：

```
logs/quote-block/quote-block-20261208.jsonl        每秒一条原始样本
logs/quote-block/quote-block-20261208.summary.csv  分钟级汇总
logs/quote-block/quote-block-20261208.err          自动生成的报告
```

每条样本包含：`wire_bps / wire_bps_10s / wire_bytes_total / wire_rx_queue / wire_retrans /
wire_ooo / wire_rtt_ms / stored / store_rate / lag_s / hot_cpu_pct / thread_cpu_ticks /
disk{util_pct, await_ms, w_bps} / json_clients / log_counters`。

2026-12-08 实际记录窗口：**09:19–10:30**，共 4245 个样本。

---

## 4. 排查过程（按问题推进）

### 4.1 Q1：怎么区分 provider、quote_server、磁盘？

**做法**：用“线路到达率 vs 落库率”做第一刀，再用“线程 CPU / 磁盘 await”做第二刀。

- **线路到达**：`ss -tin` 的 `bytes_received` 增量（10 秒平滑）。
- **落库率**：`quote_server_data` 日志的 `stored` 增量。
- **判据**：线路到达 ≈ 落库 → 数据本来就没到那么快（provider/链路）；线路到达 >> 落库 → 数据到了但存不下去（本机）。
- **本机再分**：DbWriter 线程 CPU 高 → CPU；CPU 低 + 磁盘 await 高 → 磁盘；两者都低 → 等锁/等提交。

**中途踩的坑**：`last_exch` 被误当成“逐条延迟”。它其实是“最后一条被写入记录的交易所时间”，跨类别交错时会来回跳，单点滞后会被最老批次放大（见 4.9）。

### 4.2 Q2：采样采的是谁？

- ① 采的是 **quote_server 持有的 51522 TCP socket 的内核计数器**（不是 provider 内部）。
- ② 采的是 **quote_server 进程的线程 CPU**。
- ③ 采的是 **quote_server 自己 db_writer 线程打印的水位**。
- ④ 采的是 **/proc/diskstats（全系统磁盘）**，不是 quote_server 单进程 I/O。
- 不采 provider 内部状态；provider 是黑盒，只能通过“到达本机的速率”推断。

### 4.3 Q3：51567 socket 转发是在写库前还是写库后？

**从二进制符号和调用顺序可以直接确认**（`quote_server` 未 strip）：

`DbWriter::drain_and_store()` 反汇编：

| 地址 | 调用 |
|---|---|
| `0x43d57b` | `QuoteDb::append(...)`（内部 `mdbx_put`） |
| `0x43d580` | `test %al,%al; jne ...` → **append 成功才继续** |
| `0x43d66b` | `DbWriter::broadcast_json(...)` |
| `0x43d685` | `qbatch::append(...)` |
| `0x43d6e4` | `QuoteDb::flush()`（每 100,000 条） |

结论：

- **转发在写库之后（append 之后），但在事务提交（flush）之前**。
- 转发和写库在**同一个 DbWriter 线程**，串行执行。
- 所以：
  - 51567 最多比 MDBX 读者早一个 BATCH（10 万条，~1.4s），不会早出几分钟；
  - 写库慢会**直接**拖慢 51567，反之 JSON 序列化也会占写库线程时间；
  - `json_sinks` 为空时 `broadcast_json` 直接返回，零成本；有客户端时每条记录要做 4–7 次 `snprintf` + 每客户端一次加锁入队。
- `writer not ready, drop rec` 在 `Session::on_data`（接收/解析线程），writer 未就绪时记录在接收侧就被丢弃，append 和 JSON 都轮不到。

### 4.4 Q4：写库慢会不会拖慢 socket？

**会，而且是结构性的**：同一条 DbWriter 线程、同一个循环体。写库慢 → 循环转得慢 → 51567 也慢；flush 阻塞时这段时间 socket 一条都不发。

反过来，socket 客户端也会拖慢写库：`broadcast_json` 在 writer 线程里做 JSON 序列化和扇出。慢客户端本身有 `OutQueue` + `sink slow consumer, drop` 保护，不会无限反压 writer，但它连着的那段时间成本已经付了。

> 因此：**“51567 慢”不能作为“provider 慢”的证据**，它可能只是写库慢的连带结果。

### 4.5 Q5：为什么延迟几分钟？

**关键修正**：不能用 `last_exch` 直接当逐条延迟。真正的分钟级延迟来自**累积供需差**。

用 MDBX 扫描出的“每分钟真实记录量”（按交易所时间）对比 10 Mbps 的服务能力（≈56k 条/秒 ≈ 3.36M 条/分钟）：

| 分钟 | 需求/秒 | 累计超额（条） | 等效滞后（分钟） |
|---|---:|---:|---:|
| 09:30 | 197,948 | 1,822,076 | 0.54 |
| 09:31 | 107,816 | 4,931,024 | 1.47 |
| 09:32 | 79,748 | 6,355,900 | 1.89 |
| 09:33 | 69,454 | 7,163,119 | 2.13 |
| 09:34 | 68,237 | 7,897,341 | 2.35 |
| 09:35 | 71,521 | 8,828,574 | 2.63 |
| 09:36 | 64,966 | 9,366,535 | 2.79 |
| 09:37 | 63,013 | 9,787,326 | 2.91 |
| 09:38 | 61,134 | 10,095,367 | 3.00 |
| 09:40 | 66,721 | 10,673,170 | **3.18** |
| 09:45 | 45,479 | 8,463,071 | 2.52 |
| 09:50 | 47,675 | 6,200,306 | 1.85 |
| 09:55 | 34,904 | 795,206 | 0.24 |
| 09:56 | 33,904 | -530,552 | -0.16（开始排空） |

- **09:30 需求是容量的 3.5 倍**，之后 1.9x、1.4x、1.2x，直到 09:38 才降到容量以下。
- 累积超额峰值 ~10.7M 条 ≈ **3.2 分钟容量**。
- `last_exch` 最大 9.7 分钟是**队列里最老的那一批**（类别/批次交错），平均队列 ~3 分钟，两者不矛盾。

> 为什么不是几秒：需求不是瞬时冒一下，而是连续 8–10 分钟高于容量，队列按 `(需求−容量)×时间` 线性累积。

### 4.6 Q6：延迟时网络是什么情况？

滞后区（09:30–10:02）vs 追平区（10:03–10:29）：

| 指标 | 滞后区 | 追平区 | 说明 |
|---|---|---|---|
| 线路速率（10s 平滑） | p50 **9.75** / p90 **10.01** / p99 **10.25** Mbps | p50 5.95 / p90 7.94 | 滞后区贴 10 Mbps 上限 |
| Recv-Q | p50/p90 **0**，p99 881B，max 20KB | p50/p90 0 | 内核无积压，quote_server 读得过来 |
| RTT | **31.992 ms 恒定** | 31.992 ms | 无本机侧排队延迟 |
| TCP 重传 | **0** | 0 | 无丢包/重传 |
| 上游连接数 | **1** | 1 | 无断连/重连 |
| 乱序 `rcv_ooopack` | **44.6 个/秒**（32 分钟 86,943） | 1.6 个/秒（2,522） | 饱和时每 MB 乱序约 18 倍，但 SACK 吸收，无重传 |

结论：**管道满了，但 TCP 健康**。不是丢包、不是重传、不是抖动、不是接收端读不过来；队列在链路/上游。

### 4.7 Q7：10 Mbps 的证据？为什么 1 秒图时高时低？

**1 秒确实在抖，10 秒/60 秒平均贴死 10 Mbps。** 三个尺度分开看：

| 尺度 | 结果 |
|---|---|
| 1 秒 | min 3.99 / p50 9.79 / p90 12.26 / p99 14.50 / max **15.59** Mbps，stdev 1.95 |
| 10 秒平滑 | min 8.86 / p50 9.75 / p90 10.02 / p99 10.25 / max 10.53 Mbps，stdev 0.24 |
| 60 秒滚动 | min 9.54 / p50 9.73 / max 9.99 Mbps，stdev 0.09 |
| 09:30–10:02 累计 | **2.302 GB / 1890s = 9.745 Mbps** |

独立验证（与行情无关的下载）：

```
4 路并发下载聚合 = 9,993,212 B / 8s = 1.249 MB/s = 9.99 Mbps
```

反向验证：10:03 后需求降下来，10s 平滑 p50 从 9.75 掉到 **5.95 Mbps** → 不是采样偏差，是“需求 > 10 Mbps 时才顶到 10”。

1 秒抖动来自：令牌桶允许 burst、provider 批量下发、TCP 拥塞窗口/延迟 ACK。**长窗口贴顶才是带宽上限的证据。**

### 4.8 Q8：4 小时 10 Mbps vs 73 GB DB，怎么对上？

20261208 最终计数：

```
tick  22,193,420 × 260 B =  5.77 GB
order 387,635,437 ×  96 B = 37.21 GB
index  3,581,845 ×  80 B =  0.29 GB
─────────────────────────────────────
原始记录合计              = 43.27 GB
mdbx.dat                  = 73.01 GB   （×1.69）
```

线路量：

- 10 Mbps 只在 **09:30–10:02 这 32 分钟**打满，约 2.3 GB；
- 其余时段 0.3–8 Mbps；
- 全天线路净荷 ≈ **9–10 GB**（413M 条 × ~22–23 B/条）。

放大链：

```
线路（压缩）≈ 9–10 GB
   ↓ 解压：~22 B/条 → 260/96/80 B 定长结构体
原始记录      = 43.27 GB        （约 4.3–4.6x）
   ↓ MDBX 页填充 / COW / 空闲页 / 预分配
mdbx.dat      = 73.01 GB        （1.69x）
```

> 17.6 GB 是“4 小时全程满速”的上界；实际只有 32 分钟满速。73 GB 与 10 Mbps 不矛盾：
> **线路压缩比 ~4.5x + MDBX 开销 1.69x ≈ 7.5x**。

### 4.9 关键修正：`last_exch` 不是逐条延迟

`quote_server_data` 日志的 `last_exch` 是“最后一条被写入记录的交易所时间”。它跨类别、跨批次交错，会反复回退（09:30–10:02 多次从 09:37 跳回 09:30），所以：

- 单点 `lag = wall - last_exch` 会被**最老批次**放大到 4–10 分钟；
- 它不是“每条行情都晚了 10 分钟”。

**逐条证据**：MDBX 每条记录带 `LocalTime`（发送端落地时间）。扫描结果（order 115M 条、tick 4.6M、index 1.2M）：

| 类别 | 09:30（交易所分钟） | 09:31–10:05 |
|---|---|---|
| order | mean 6.09s，max 15.0s；0 条 >30s | mean 0.08–0.11s，max 0.3s，**100% ≤1s** |
| tick | mean 0.79s，max 2.3s；0 条 >5s | mean 0.76–0.79s，max 1.8–1.9s；0 条 >5s |
| index | mean 1.14s，max 3.4s；0 条 >5s | mean 1.1–1.2s，max 1.8–4.8s；0 条 >5s |

> 注意：`LocalTime` 是**发送端（quote_push）**的时间，不是本机落库时间。证据：
> `Session::on_data` / `DbWriter::drain_and_store` / `submit` 都没有调用 `clock_gettime`，
> 二进制里的 `clock_gettime` 全在 libmdbx 内部；字段在结构体里也是由发送端填写。
>
> 所以上表证明的是 **provider 内部处理只有秒级**，不能证明端到端只有秒级。

**端到端延迟反推**（provider 时间 → 本机落库）：

- 取 order `recvIdx=70,500,000`：交易所时间 `09:46:10.460`，`LocalTime=09:46:10.717`。
- 该 recvIdx 落库时总 `stored≈75.0M`，对应数据日志 **09:48:50–09:49:00**。
- **端到端约 165 秒（2.5–3 分钟）**，既不在 provider 处理里，也不在写库线程里 → 在链路排队。

> 逐条精确的“本机落地时间”没有落库；上面的 2.5–3 分钟是用 DB 写入进度反推的。
> 要逐条精确，需要 tcpdump 抓 51522、或给 quote_server 加落地时间日志（当前不可改）。

---

## 5. 证据汇总表

| # | 证据 | 数值 | 支持结论 |
|---|---|---|---|
| 1 | 4 路并发下载聚合 | 9.99 Mbps | 本机入口 ~10 Mbps |
| 2 | 行情 60s 滚动平均 | 9.54–9.99 Mbps | 行情流被同一上限压住 |
| 3 | 31.5 分钟累计 | 2.302 GB / 1890s = 9.745 Mbps | 长窗口贴顶，非采样偏差 |
| 4 | 10:03 后 10s p50 | 9.75 → 5.95 Mbps | 需求降下来后不再顶上限 |
| 5 | Recv-Q | p50/p90 = 0 | 本机内核无积压 |
| 6 | TCP 重传 | 全程 0 | 无丢包/重传 |
| 7 | RTT | 31.992 ms 恒定 | 无本机侧排队 |
| 8 | 上游连接数 | 全程 1 | 无断连 |
| 9 | quote_server CPU | 18% of one core | 写库线程不是瓶颈 |
| 10 | 磁盘 await | 0.4–1.4 ms | 磁盘不是瓶颈 |
| 11 | `db_open_fail` / `writer_not_ready` / `bad_rec` / `parse_fail` | 全 0 | 无丢弃/错误 |
| 12 | 累积供需模型 | 峰值超额 10.7M 条 ≈ 3.2 分钟 | 分钟级队列 |
| 13 | `last_exch` | 09:50:10 最大 584s（9.7 分钟） | 最老批次，不是逐条 |
| 14 | provider 内部延迟扫描 | 0.1–15s | provider 应用不积压 |
| 15 | DB 写入进度反推 | 单条 ~165s | 延迟在链路 |
| 16 | 73 GB DB / 43.27 GB 原始记录 | ×1.69 | MDBX 开销 |
| 17 | 线路 ~9–10 GB / 原始 43.27 GB | ×4.3–4.6 | 线路是压缩的 |

---

## 6. 排除矩阵

| 假设 | 如何排除 | 结果 |
|---|---|---|
| provider 应用积压几分钟 | 逐条 `LocalTime - 交易所时间` 全量扫描 | 排除（0.1–15s） |
| quote_server 写库 CPU 打满 | 线程 CPU 采样 | 排除（18% of one core） |
| 磁盘写慢/fsync 慢 | `/proc/diskstats` await/util | 排除（await 0.4–1.4ms） |
| 本机接收端读不过来 | `Recv-Q` | 排除（p50/p90 = 0） |
| 丢包/重传导致卡顿 | `retrans` | 排除（全程 0） |
| 上游断连/重连 | `upstream_conns` | 排除（全程 1） |
| 数据丢失 | `writer_not_ready`/`bad_rec`/`parse_fail` | 排除（全 0） |
| quote_server 转发是写库前 | 反汇编调用顺序 | 排除（append 后、flush 前，同线程） |
| 10 Mbps 是采样偏差 | 4 路并发下载 + 60s 滚动 + 累计 | 排除（独立验证 9.99 Mbps） |
| 80 GB DB 与 10 Mbps 矛盾 | 原始记录 43.27 GB + MDBX 1.69x；线路压缩 4.5x | 排除（账能对上） |

---

## 7. 结论

1. **provider 应用没有积压**：逐条发送端处理延迟只有 0.1–15 秒。
2. **quote_server 和磁盘不是瓶颈**：CPU 18%、磁盘 await <1.5ms、无丢弃/错误。
3. **瓶颈在本机公网入口 ~10 Mbps**：开盘 09:30 需求 198k 条/秒，是容量（~56k 条/秒）的 3.5 倍，连续 8–10 分钟高于容量。
4. **延迟是队列，不是逐条卡顿**：累积超额峰值 ≈ 3.2 分钟容量；`last_exch` 最老批次 ~9.7 分钟。
5. **`last_exch` 不能直接当逐条延迟**：它跨类别交错，会回退；判断逐条延迟要用“发送端时间 + 本机落库进度”或接收端逐条落地时间。
6. **09:25 的 620s 是竞价批次语义**：09:15 的竞价委托在 09:25 集中下发，时间戳仍是 09:15，不完全是链路延迟。

---

## 8. 修复建议与验证

### 8.1 修复

1. **升公网/EIP 带宽**：从 10 Mbps 升到 50–100 Mbps（实例 `ecs.c9i.2xlarge`，EIP `39.101.1.234`，cn-wulanchabu）。
2. 或让行情源走**同地域 VPC / 专线 / 内网**，绕开公网 10 Mbps。
3. 与 provider 确认**单客户端出口带宽**是否也配了 10 Mbps（本机 4 路下载已证明本机入口是硬上限，但 provider 侧也需确认）。

### 8.2 验证

升完带宽后，同一时间窗口复测：

```bash
python3 tools/quote_block_probe.py --until 10:30
python3 tools/quote_block_probe.py --report logs/quote-block/quote-block-<date>.jsonl
```

预期：

- 09:30–10:02 的 `wire_bps_10s` 能超过 1.25 MB/s；
- `lag_s` 保持在秒级；
- 累积供需模型不再出现 3 分钟级超额；
- `Recv-Q` 仍为 0、`retrans` 仍为 0。

---

## 9. 未解与后续

1. **逐条本机落地时间没有落库**：目前端到端延迟是用 DB 写入进度反推的。要精确到逐条，需要：
   - 51567 上挂一个只记录到达时间的探针（会增加 JSON 序列化成本）；
   - 或 `tcpdump` 抓 51522，按帧时间戳对齐；
   - 或让 quote_server 在收包时写本地落地时间（需要改源码，当前不可改）。
2. **10 Mbps 的 enforcement 点**：4 路下载证明本机入口是 ~10 Mbps，但具体是 EIP 带宽、带宽包、NAT、还是 provider 出口，需要在云控制台/provider 合同确认。
3. **`last_exch` 指标不可靠**：建议后续监控改用“接收端逐条落地时间”或“DB 写入进度 + 发送端时间”，不要只用 `last_exch`。

---

## 10. 附录

### 10.1 关键命令

```bash
# 线路
ss -H -tin state established '( sport = :51522 )'
# 采样工具
python3 tools/quote_block_probe.py --until 10:30
python3 tools/quote_block_probe.py --report logs/quote-block/quote-block-20261208.jsonl
# 写库水位
tail -1 /srv/quote/logs/quote_server_data_$(date +%Y%m%d).log
# 磁盘
iostat -x 1 1
# DB 计数
/srv/quote/bin/quote_query /srv/quote/data/20261208
```

### 10.2 逐条延迟扫描工具（在 live-quote 仓库）

```bash
cd /home/liuhong/live-quote/rust-src
cargo build --release --offline --example recv_delay
./target/release/examples/recv_delay /srv/quote/data/20261208 order 70500000 5
cargo build --release --offline --example delay_hist
./target/release/examples/delay_hist /srv/quote/data/20261208 order 1 115000000
```

> 扫描用 `read_range` 200k 条/批流式读，只在内存保留“每分钟聚合桶”，不会整体读入 73 GB 文件。

### 10.3 数据文件

```
Qsg_Monitor/logs/quote-block/quote-block-20261208.jsonl
Qsg_Monitor/logs/quote-block/quote-block-20261208.summary.csv
Qsg_Monitor/logs/quote-block/quote-block-20261208.err
```

### 10.4 20261208 最终计数

```
tick=22,193,420  order=387,635,437  index=3,581,845  total=413,410,702
raw records = 43.27 GB
mdbx.dat    = 73.01 GB  (×1.69)
```

# MDBX 数据接入架构改造方案

**日期**: 2026-09-14  
**背景**: socket(51567) JSON 流无 bid/ask 字段，且 quote_server 源码不可改  
**决策**: 新增独立进程从 MDBX 读数据，替代 socket 作为实时数据源

---

## 一、问题与结论

### 已确认的事实
| 数据源 | bid/ask | 能否改 |
|--------|---------|--------|
| socket 51567 JSON | ❌ 无 | ❌ quote_server 源码不可改 |
| MDBX `/srv/quote/data/<YYYYMMDD>/` | ✅ 10档完整 | ✅ 只读并发，Rust 已能读 |
| CSV 导出 | ✅ 10档完整 | ✅（盘后） |

### 结论
MDBX 是唯一完整的实时数据源。用 Rust 编译常驻 reader 进程，从 MDBX 增量读 tick（含 bid/ask），通过 stdout JSON Lines 喂给 Python service。

---

## 二、四个关键问题的答案

### 问题 1：实时和回放一致性

**统一字段名（snake_case），与 CSV 完全一致。**

- 回放：CSV → `parse_tick_row` → QuoteTick（字段 `bid_p1`, `bid_v1`...）
- 实时：MDBX → Rust decode → JSON（字段 `bid_p1`, `bid_v1`...，与 CSV 同名）→ Python → QuoteTick

Rust reader 输出 JSON 时，字段名严格对齐 CSV 表头（`code/time/price/.../bid_p1/bid_v1/...`），
Python 侧用一个统一的解析函数构造 QuoteTick，两条路径零差异。

### 问题 2：实时写入，如何跟上推送速度

**答案：增量消费 + 游标持久化，不用 socket bizindex，不用 mdbx.lck。**

- `mdbx.lck` 是写端（quote_server）的锁文件，**只读端不需要碰它**。
- MDBX 是 mmap 只读并发库：`read_range(cat, cursor, 0)` 每次开启新的只读事务，
  能看到**最近一次批量提交后**的所有数据。
- 消费模式：
  ```
  cursor = 持久化的 nextRecvIdx
  loop:
      rows = read_range(tick, cursor, 0)   # 从游标读到当前已提交末尾
      for (recv, bytes) in rows: 输出、消费
          cursor = recv + 1
      if 追到末尾: sleep(poll_ms) 后继续
  ```
- 游标（nextRecvIdx）持久化到 SQLite（复用 `state_store` 模式），重启从 `游标+1` 续读。

**已知延迟风险**：quote_server 写端 `BATCH=100000` 才提交事务，tick 尾部可能延迟
（实测 tick 最新时间落后约 4 分钟，需在部署后量化）。这是 MDBX 数据源固有特性，
属于"正确性优先于毫秒级实时"的取舍（socket 虽快但缺 bid/ask）。

### 问题 3：业务流程重构

- ❌ 删除 `LiveJsonQuoteSource`（socket 消费）
- ✅ 新增 `MdbxQuoteSource`（Rust 子进程 stdout 消费）
- ✅ `QuoteControl` 的 live 分支改用 `MdbxQuoteSource`
- ✅ 回放分支（CSV）保持不变
- ✅ `_consume_tick` 消费链路（封板推算/题材/bar 聚合）完全不变

### 问题 4：服务器重启快速回放

- MDBX 是落地数据，当日完整保留。
- 游标持久化 → 重启后从 `游标+1` 断点续传。
- 若重启期间落后（例如停机 30 分钟），reader 提供 `--catchup` 追赶模式：
  从游标快速读到底（不 sleep），追上最新后自动转实时轮询。
- 极端情况可指定 `--start 1` 全量重放当日 tick。

---

## 三、架构图

```
quote_server (C++, 写)
    ↓ 写
/srv/quote/data/<YYYYMMDD>/mdbx.dat (MDBX mmap)
    ↓ 只读并发
[Rust quote_live 进程]  ← 新增，常驻
    ↓ stdout JSON Lines (snake_case + bid/ask 2档)
[Python MdbxQuoteSource]  ← 新增，subprocess
    ↓ QuoteTick
QuoteControl._consume → 封板推算 / 题材 / bar 聚合（不变）
```

---

## 四、实施步骤

1. ✅ 调研 MDBX API（`read_range`/`count`/decode）
2. ⬜ 写 Rust `quote_live` reader（输出 JSON Lines）
3. ⬜ 编译 + 验证 bid/ask 实时数据非空
4. ⬜ 写 Python `MdbxQuoteSource` + 游标持久化
5. ⬜ 重构 `QuoteControl` live 分支
6. ⬜ 端到端验证（实时 bid/ask → 封板推算）

---

## 五、字段映射（Rust JSON ↔ QuoteTick）

Rust 输出 JSON（snake_case，前 2 档够用，与 QuoteTick 模型一致）：

```json
{
  "code": "600088", "time": "09:31:00.000",
  "price": 13.4, "acc_volume": 100000, "acc_turover": 1340000.0, "match_item": 100,
  "pre_close": 12.18, "open": 12.2, "high": 13.4, "low": 12.1,
  "upper_limit": 13.4, "lower_limit": 10.96,
  "bid_p1": 13.39, "bid_v1": 50000, "bid_p2": 13.38, "bid_v2": 30000,
  "ask_p1": 13.4, "ask_v1": 100, "ask_p2": 13.41, "ask_v2": 200,
  "ask_orders": 100, "bid_orders": 5000,
  "send_idx": 123456, "recv_idx": 8809149
}
```

注意 `bid_v1` 等是 i32（可能为负），Python 侧需 `& 0xFFFFFFFF` 转 uint32（与 CSV 路径一致）。

---

## 六、待验证的关键假设

1. **今日 MDBX tick 的 bid/ask 字段非全 0**（编译 quote_live 后立即验证）
2. **quote_server 提交频率**能否满足延迟要求（量化 BATCH 延迟）
3. **Rust 子进程 stdout 缓冲**：需 `--line-buffered` 或逐行 flush，避免 Python 读不到实时数据

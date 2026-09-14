# MDBX 数据接入架构改造完成报告

**日期**: 2026-09-14  
**改动**: 实时行情数据源从 socket(51567) 切换到 MDBX  
**状态**: ✅ 端到端验证通过，已提交 dev

---

## 一、背景与决策

socket(51567) JSON 流只含基础字段（price/volume/amount），**缺 bid/ask**，且 quote_server 源码不可改。
而 MDBX 落地的 tick 记录（260 字节）含完整 10 档买卖盘。决策：新增独立进程从 MDBX 读数据。

## 二、架构（最终形态）

```
quote_server(写) → /srv/quote/data/<YYYYMMDD>/mdbx.dat
    ↓ 只读并发
[Rust quote_live 常驻进程]   ← 新增，增量读 tick，输出 JSON Lines
    ↓ stdout（snake_case 字段，与 CSV 回放一致）
[Python MdbxQuoteSource]     ← 新增，subprocess 消费
    ↓ QuoteTick
QuoteControl._consume → 封板推算 / 题材 / bar 聚合（不变）
```

## 三、交付物

| 文件 | 说明 |
|------|------|
| `service/rust/quote_live.rs` | Rust reader 源码（归档） |
| `service/bin/quote_live` | 编译好的二进制（1.1MB） |
| `service/app/quote/mdbx_source.py` | Python 消费源 + 游标持久化 |
| `service/app/quote/source.py` | 新增 `parse_mdbx_line`（字段与 CSV 一致） |
| `service/app/quote/control.py` | live 分支改用 MdbxQuoteSource |
| `docs/mdbx_ingest_architecture.md` | 方案文档 |

## 四、四个关键问题的落地

### 1. 实时/回放一致性 ✅
Rust reader 输出字段名与 CSV 表头**完全一致**（snake_case：`bid_p1`/`bid_v1`/...），
`parse_mdbx_line` 与 `parse_tick_row` 用同一套字段映射。bid_v/ask_v 的 i32→uint32 转换两条路径一致。

### 2. 跟上推送速度 ✅
- **不用 socket bizindex，不用 mdbx.lck**（那是写端锁，读端不需要）。
- `read_range(cat, cursor, READ_BATCH=2000)` 增量消费，每次开新只读事务看到最新提交数据。
- 游标(RecvIdx)持久化到 SQLite（`/nas/qsg_monitor/state/mdbx_cursor.db`），重启断点续传。
- 分批读取修复了 `n=0` 一次性读全库（960 万条）的内存爆炸问题。

### 3. 业务流程重构 ✅
- 删除 live 分支对 `LiveJsonQuoteSource` 的依赖（文件保留作历史）。
- `QuoteControl._build_source` 的 live 分支改调 `MdbxQuoteSource(date=今日)`。
- 回放分支（CSV）与 `_consume_tick` 消费链路**完全未动**。

### 4. 服务器重启快速回放 ✅
- MDBX 落地数据 + 游标持久化 → 重启从 `游标+1` 断点续读。
- 已验证游标落盘（`next_recv_idx=1018001`），重启不会从头追赶。

## 五、验证结果（实测）

| 验证项 | 结果 |
|--------|------|
| Rust reader 读今日 MDBX | ✅ tick 979 万条，含 bid/ask |
| bid/ask 数据流入 market | ✅ 44 只监控股全部有值 |
| 封板状态推算 | ✅ 首封/回封(炸N次)/封单金额全部恢复 |
| 游标持久化 | ✅ 每 1000 条落盘，断点续传 |
| 负 bid_v 转 uint32 | ✅ `& 0xFFFFFFFF` 与 CSV 一致 |

**封板推算样例**（修复前全是 0）：
```
688244 永信至诚 bid_p1=16.44=涨停价 seal=首封 sealed=True seal_amt=22259.9万
002585 双星新材 seal=回封(炸5次) sealed=True seal_amt=31333.9万
```

## 六、关键发现（需知悉）

### 1. tick 数据约 20 分钟延迟
- 实测：当前 11:32，MDBX 最新 tick time=11:11。
- 这是**上游推送/quote_server 批提交固有特性**，非本架构引入（socket 同样落后）。
- 对封板监控的影响：分钟级延迟可接受，但非毫秒级实时。

### 2. 首次启动追赶耗时
- 游标从 1 开始追赶全天 960 万条 tick，约需 5-16 分钟（受 `_consume_tick` 全链路处理拖慢）。
- 之后游标持久化，重启只需追中断期间的增量，秒级。

### 3. 追赶速度需关注
- 若 `_consume_tick` 处理速度 < 实时数据到达速度，会一直落后。
- 建议后续优化：首次启动用 `--catchup` 快速模式（只更新快照，跳过封板/题材/bar 的逐条重算）。

## 七、后续优化建议（未做）

1. **首次启动 catchup 加速**：启动时若落后很多，先用快速追赶模式追到最新，再转入实时逐条消费。
2. **量化延迟监控**：健康检查增加「MDBX 最新 tick 时间 vs 当前时间」的延迟指标。
3. **回放一致性自动化测试**：用同一份 tick 数据同时喂 CSV 回放和 MDBX 实时，断言封板推算结果一致。
4. **清理 dead code**：确认无引用后删除 `live_json.py`。
5. **Rust reader 编译自动化**：把 `cargo build` 纳入部署脚本，避免二进制与源码漂移。

## 八、dev → main 同步说明

本次为重大架构改动，按开发规范**仅在 dev 分支提交**，**未合并 main**。
待您确认后，方可将 dev 同步到 main（main 后端需重新部署 `service/bin/quote_live` + 新代码）。

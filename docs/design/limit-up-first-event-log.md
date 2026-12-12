# 首次触板 / 首次炸板事件日志（`limit_up_first_log`）

> 2026-12-12 起：**盘中不再写表**。行由收盘阶段从盘中快照表导入
> （`service/app/audit/snapshot_import.py`），再由收盘因子段补分
> （`service/app/audit/close_fill.py`）。盘中 `live_audit` 只写 jsonl 审计日志。
>
> 代码：`service/app/audit/snapshot_import.py`（收盘建行）、
> `service/app/audit/close_fill.py`（收盘补 249 参数/分数）、
> `service/app/audit/live_audit.py`（盘中状态机 + jsonl）、
> `service/app/persistence/limit_up_log.py`（落库）、
> `service/app/persistence/schema.py`（表结构 / 迁移）。

## 1. 事件定义

**当前只生成 `first_touch`**（收盘从盘中快照表导入）；`first_break` 的判定逻辑仍在
`live_audit` 的 jsonl 审计里，但不入库（盘中表不保留炸板时刻）。

若将来恢复事件表：每票每天只记两个**首次事件**，之后的事件全部忽略（latch `DONE`）：

| `event_type` | 判据 | 时点语义 |
|---|---|---|
| `first_touch` | `price >= upper_limit - 1e-6` | 成交价第一次打到涨停价 |
| `first_break` | `first_touch` 之后第一次 `price < upper_limit - 1e-6` | 首次触板后的第一次炸板 |

口径要点：

- **炸板不看 `bid_v1`**（与看板的 `is_sealed = price >= ul AND bid_v1 > 0` 不同）：
  只要触板后价格跌破涨停价就记，因此"触板未封、秒回落"的票也会有一行 `first_break`。
- **时间窗口**：`start_time <= tick_time < end_time`，默认
  `09:30:00 ~ 14:57:00`（`QSG_SCORE_AUDIT_START_TIME` /
  `QSG_SCORE_AUDIT_END_TIME`）。开盘竞价与收盘集合竞价都不算。
- **同一 tick 不可能出两条事件**（触板要求 `price >= ul`，炸板要求 `< ul`）。
- `price <= 0`、`upper_limit <= 0` 的脏 tick 不参与判定。
- 已知边界：
  - 14:56:5x 触板、14:57 之后才跌破 → 没有 `first_break`（收盘竞价已排除）；
  - 一直封到收盘 → 只有 `first_touch`；
  - 同一 tick 内触板又回落无法分辨（逐 tick 状态机的粒度）。

## 2. 表结构

```sql
limit_up_first_log(
  trade_date, ts_code, event_type,      -- PK(trade_date, ts_code, event_type)
  name, tick_time, tick_ns,
  price, upper_limit, pre_close, pct_chg,
  model_id, model_version, seal_prob,   -- limit_up_v3（249 特征）收盘快照现算
  feature_ts_event_ns, feature_count, feature_missing,
  features_text,                        -- 249 参数 JSON（key = signal.field）
  created_at,
  eval_at, eval_mode                    -- 'close'；评估时刻与口径
)
```

- 每票每天最多 2 行；`INSERT OR IGNORE` 保留每类第一条。
- **一行的两套时间语义**：
  - `tick_time` / `tick_ns` = **首次入池时刻**（快照表 `time`，入池后冻结）；
  - `price` / `pct_chg` = 快照表**最新值**（收盘时即收盘口径）；
  - `features_text` / `seal_prob` / `feature_count` = **收盘快照**（`eval_mode='close'`）。
- 收盘两阶段：阶段 1.2 `app.audit.snapshot_import` 从
  `first_board_intraday_snapshot` ∪ `consecutive_intraday_snapshot` 按
  `limit_up_v3.seal_prob >= 0.837383`（`QSG_LIMIT_UP_LOG_MIN_SEAL_PROB`）建行
  （`INSERT OR IGNORE`，`eval_mode='event'` 的初始态）；阶段 1.5
  `app.audit.close_fill` 用冻结因子段统一覆盖 249 参数与收盘口径分数。
  原因：盘中因子段可能还没发布全部信号（实测 2026-12-08 002086 在 09:38:33
  只有 43/249 列有值），收盘段才是完整、可复现的。

## 3. 迁移

旧结构 PK = `(trade_date, ts_code)`（每票每天一行）。`init_immutable_db` 启动时
调用 `_migrate_limit_up_log_events`：事务内 `RENAME → CREATE → INSERT SELECT → DROP`，
旧行统一补 `event_type='first_touch'`。幂等；表不存在时直接按新结构建。

## 4. 回放 / 重跑

- 切换 replay 时 `QuoteControl` 调 `reset_limit_up_log(date)` 清当日行，
  并调 `live_audit.reset(date)` 清进程内状态机（否则同一进程内 live→replay
  会被上一轮的 latch 挡住）。
- 收盘两阶段写入后（阶段 1.2 建行 + 阶段 1.5 补分）；也可手动跑
  `tools/import_limit_up_from_snapshot.py --date YYYYMMDD`（建行，带阈值）与
  `tools/backfill_limit_up_log.py --date YYYYMMDD`（用收盘因子段补 249 参数）。

## 4.1 收盘写入与填充

**触发（只认数据证据，不看墙钟）**

```
close_watcher（墙钟 15:05 起尝试，失败每 10 分钟重试）
  └─ close_main
       阶段1   因子回放 → 段冻结 + marker.saw_close
       if rc≠0 or !saw_close → 停止（不写，等重试）
       阶段1.2 import_limit_up_log_from_snapshots()   快照表 → 建 first_touch 行
       阶段1.5 fill_limit_up_log_from_snapshot()      因子段 → 249 参数 + 收盘分
```

`saw_close` = `[close_tick_time, close_tick_time + grace]`（默认 15:00:00~15:00:30）
内收到过 tick。`grace=0` 会让窗口为空、`saw_close` 永远为 false。

**并发约束**

| 约束 | 说明 |
|---|---|
| 阶段 1.2 只 INSERT OR IGNORE | 按 `(trade_date, ts_code, event_type)` 幂等，重跑只补缺行 |
| 阶段 1.5 只 UPDATE、不 INSERT | 行由阶段 1.2 创建；填充不会凭空造行 |
| 单事务 + `BEGIN IMMEDIATE` + `busy_timeout` | 与 backend 写入串行化 |
| 快照只读一次 | 整市场一次 `FactorSnapshot.read()`，不逐票扫段 |
| 幂等 | 同一份段重跑结果逐位相同；watcher 重试安全 |
| 按 `(trade_date, ts_code)` 更新 | 同票多行共用同一份收盘快照 |

## 5. 审计 JSONL

`live_audit` 仍逐 tick 推进状态机并写
`logs/score-audit/score-audit-<date>.jsonl`（**只写日志，不写表**）：

| 事件 | `event` | `source` |
|---|---|---|
| 首次触板 | `limit_up_score` | `tick_first_touch` |
| 首次炸板 | `limit_up_break` | `tick_first_break` |

两条记录都带 `event_type` 字段，便于与表行对齐。

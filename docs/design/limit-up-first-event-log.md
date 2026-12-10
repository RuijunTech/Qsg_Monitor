# 首次触板 / 首次炸板事件日志（`limit_up_first_log`）

> 代码：`service/app/audit/live_audit.py`（判定与出分）、
> `service/app/persistence/limit_up_log.py`（落库）、
> `service/app/persistence/schema.py`（表结构 / 迁移）。

## 1. 事件定义

每票每天只记两个**首次事件**，之后的事件全部忽略（latch `DONE`）：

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
  - 事件元数据（`tick_time` / `tick_ns` / `price` / `pct_chg`）= **触板那一刻**；
  - `features_text` / `seal_prob` / `feature_count` = **收盘快照**（`eval_mode='close'`）。
- 盘中 `live_audit` 只写事件元数据（`eval_mode='event'`、分数为空）；收盘时由
  `close_main` 阶段 1.5（`app.audit.close_fill`）用冻结因子段统一覆盖。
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
- 盘中/回放写入的行只有事件元数据（`feature_count=0` / `seal_prob=NULL`）；
  收盘后由 `close_main` 阶段 1.5 自动填充，也可手动跑
  `tools/backfill_limit_up_log.py --date YYYYMMDD` 重填
  （填的是收盘快照，不是事件时刻值）。

## 4.1 收盘填充（`app.audit.close_fill`）

**触发（只认数据证据，不看墙钟）**

```
close_watcher（墙钟 15:05 起尝试，15:40 覆盖，失败每 10 分钟重试到 16:00）
  └─ close_main
       阶段1 因子回放 → 段冻结 + marker.saw_close
       if rc≠0 or !saw_close → 停止（不写，等重试）
       阶段1.5 fill_limit_up_log_from_snapshot()
```

`saw_close` = `[close_tick_time, close_tick_time + grace]`（默认 15:00:00~15:00:30）
内收到过 tick。`grace=0` 会让窗口为空、`saw_close` 永远为 false。

**并发约束**（盘中事件写入与收盘填充是两个写者）

| 约束 | 说明 |
|---|---|
| 只 UPDATE、不 INSERT | 行由 `live_audit` 的 `INSERT OR IGNORE` 创建；填充不会造出没有事件元数据的行 |
| 单事务 + `BEGIN IMMEDIATE` + `busy_timeout` | 与 backend 写入串行化 |
| 快照只读一次 | 整市场一次 `FactorSnapshot.read()`，不逐票扫段 |
| 幂等 | 同一份段重跑结果逐位相同；watcher 覆盖轮安全 |
| 按 `(trade_date, ts_code)` 更新 | 同票的 touch/break 两行共用同一份收盘快照 |
| 未命中可重试 | 返回 `missing`；事件行还没落库时调用方延后重跑 |

## 5. 审计 JSONL

同时写 `logs/score-audit/score-audit-<date>.jsonl`：

| 事件 | `event` | `source` |
|---|---|---|
| 首次触板 | `limit_up_score` | `tick_first_touch` |
| 首次炸板 | `limit_up_break` | `tick_first_break` |

两条记录都带 `event_type` 字段，便于与表行对齐。

# 首次触板/炸板日志页（`/board/limit-up-log`）

> 2026-12-09 新增。把 `limit_up_first_log`（每票每天第一条「触板」或「炸板」）按交易日铺开，
> 供盘中观察与复盘。前端页面 `/board/limit-up-log`，后端 `GET /board/limit-up-log*`。
> 只读、不鉴权（同看板只读接口的既有决策）。

## 1. 口径

| 项 | 口径 |
|---|---|
| 数据源 | `immutable.db` 的 `limit_up_first_log`（写入方：`audit/snapshot_import.py` 收盘从盘中快照表建行 + `audit/close_fill.py` 收盘补参数/分数；盘中 `audit/live_audit.py` 只写 jsonl，2026-12-12 起不再写表） |
| 行粒度 | `(trade_date, ts_code, event_type)`；`event_type ∈ {first_touch, first_break}`，每类只留第一条（当前只生成 `first_touch`） |
| 日期列表 | 真的写过日志的交易日（降序，最多 N 个），带当日触板/炸板行数 |
| 去重 | 默认**每票一行**：同一 `ts_code` 的 `first_touch` + `first_break` 合并为一行，保留最早事件，炸板信息落 `break_tick_time / break_price / break_pct_chg`；前端「每票一行」取消勾选则展示原始事件行（`collapse=false`） |
| 封板概率过滤 | 支持 `min_seal_prob`（0~1）阈值，只保留 `seal_prob >= 阈值` 的行（缺失分滤掉）；前端输入百分数，默认 `83.7383`（= 看板的 `0.837383 × 100`，2026-12-11 由 `83.3` 对齐），清空 = 不过滤 |
| 排序 | 后端按 `tick_time ASC`；前端可点表头改排序（缺失值恒排末尾，同时间按代码稳定排序） |
| 249 参数 | 列表**不带** `features_text`；页面也不展示参数（不调用 `/board/limit-up-log/features`，端点仅保留给后端/调试） |
| 排除 ST | **名称中带 ST 的行不展示**（写侧仍落审计日志，读侧过滤）：日期列表计数、当日 `summary`、`/features` 明细同口径；2026-12-10 起生效，历史 ST 行已于同日从库中清理（备份 `logs/limit_up_first_log_st_removed_*.json`） |
| 今天 | 仍在写日志，页面默认每 15s 自动刷新（可关）；历史日期为只读快照，不轮询 |
| 日期入参 | 从看板点入时带 `?date=YYYYMMDD`（历史视图=选中日，实时=看板行情日期）；否则默认今天（有日志时）→ 最近一个有日志的交易日 |

## 2. 端点

| 端点 | 作用 |
|---|---|
| `GET /board/limit-up-log/dates?limit=60` | `{today, dates: [{trade_date, rows, first_touch, first_break}]}`；库/表不存在返回空 |
| `GET /board/limit-up-log?date=YYYYMMDD&collapse=true&min_seal_prob=0.837383` | `{date, rows, summary}`；`collapse=true`（默认）每票一行并带 `break_*`，`collapse=false` 返回原始事件行；`min_seal_prob`（0~1，可选）过滤封板概率。`summary = {rows, raw_rows, first_touch, first_break, merged, filtered_out, excluded_st, min_seal_prob}`；非法日期 400 |
| `GET /board/limit-up-log/features?date=&ts_code=&event_type=` | 单行 249 参数 `{feature_count, feature_missing, features}`；行/参数不存在 404 |

实现：`service/app/board/first_log.py`（读） + `service/app/board/router.py`（路由）。

## 3. 前端

- 页面：`frontend/app/board/limit-up-log/page.tsx`
  - 列：首次时间 / 代码 / 名称 / 现价 / 涨停价 / 涨幅 / 模型分（`seal_prob`）（不展示事件、炸板、模型、记录时间）；
  - 顶部「每票一行」默认勾选（去重）；显示「共 N 只 / 触板 N / 炸板 N / 已合并 K 行」；
  - **不展示 249 参数**：无参数列、无参数数/缺失数、无展开面板（`/features` 端点仅为后端保留，页面不再调用）；
- 数据源：`frontend/lib/useLimitUpLog.ts`（日期列表 + 按日加载）；
- 入口：看板工具栏「首次触板/炸板日志」（`components/board/BoardToolbar.tsx`），带上当前看板选中日期。

## 4. 不做的事

- 不改 `limit_up_first_log` 的写入/表结构（本页纯读）；
- 不做 SSE 推送（日志按事件落库，量小，按需刷新即可）；
- 不重算模型分、不补参数；页面不展示 249 参数。

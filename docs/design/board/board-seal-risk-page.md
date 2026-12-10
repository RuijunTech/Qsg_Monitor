# 封板风险页（`/board/seal-risk`）

> 2026-12-07 新增。把「触板 → 封板」与「封板 → 炸板」两个概率放到同一张表里，
> 供盘中观察与复盘。前端页面 `/board/seal-risk`，后端 `GET /board/seal-risk`。
> **静态展示**：页面只在加载时拉一次，不订阅推送、不自动刷新（刷新浏览器即取最新）。

## 1. 口径

| 项 | 口径 |
|---|---|
| 名单 | 当日两张**盘中表**（`first_board_intraday_snapshot` / `consecutive_intraday_snapshot`）行并集 |
| 排除 | 表本身已排除北交所与「竞价涨停 ∧ 开盘即涨停」（一字板 / 开盘封板）；页面不额外判断 |
| 门槛 | **不套**封板概率门槛（与看板的 `BOARD_INTRADAY_MIN_SEAL_PROB=0.837383` 解耦），全量展示 |
| 生命周期 | 表只增不删 → 炸板后行仍在；状态标签区分 |
| 触板时间 | `SectorEngine` 实时缓存的 `first_touch_time`；无状态时回落表内首次入池 `time`（best-effort） |
| 封板时间 | `first_seal_time`（首次 `is_sealed` 成立的 tick） |
| 封板概率 | `model_score_latest` 中 `admission_output` 指定字段（当前 `limit_up_v3.seal_prob`），原始 [0,1] |
| 炸板率 | `model_score_latest` 中 `seal_open.seal_open_prob`，**仅当 `is_sealed=true` 时返回** |
| 排序 | 后端固定按封板概率降序（无分排最后），前端不提供排序交互 |
| 刷新 | 无自动刷新；要更新就重新加载页面 |
| 收盘后 | tick 流停止后 sector 缓存与盘中表仍是当日终值，页面照常显示（不重启进程即可） |
| 鉴权 | 不做（同看板 SSE 的既有决策） |

> **2026-12-09 起 `seal_open` 模型停跑**（`model_registry.enabled=0`，见
> `docs/design/score/seal-open-12-model.md` §当前状态）：`seal_open_prob` 不再更新，
> 本页「炸板率」显示的是停跑前最后一轮 `model_score_latest` 的值（历史行不自动删），
> 并非实时；要整列回到 `-` 需按 `trade_date` + `model_id='seal_open'` 删掉当日行。

## 2. 两个概率不可互补

- 封板概率：正类 = **当日最终封板**，样本域 = 触板股票（`limit_up_v3` 249 特征）；
- 炸板率：正类 = **封板被打开**，12 维输入全部是「封板后」特征
  （封单额 / 成交额对封单的比值 / 撤单与买盘集中度 …），**炸板后不再可比**，
  所以非封板状态一律返回 `null`（前端 `-`）；字段清单见
  `docs/design/score/seal-open-12-model.md`；
- 两者都**未做概率标定**，不得当成功率，也不得做 `1 - p` 换算。页面顶部固定展示说明。

## 3. 数据流

```text
main.py::_consume_tick ──▶ SectorEngine.process(tick) ──▶ RealtimeCache
                                        │ first_touch_time / first_seal_time / seal_state / is_sealed
                                        ▼
盘中表（signal_ingest 5s 一拍） ──▶ board/seal_risk.build_rows ──▶ GET /board/seal-risk ──▶ 前端表格
model_score_latest（Runner 5s 一轮） ─┘                                    （页面加载时一次）
```

- 名单/状态：`service/app/board/seal_risk.py`
  - `_live_states` 读 `sector_state.sector_engine.all_rt()`（当前会话）；
  - `_fallback_states` 读 `sources.load_seal_status`（tick_cache → `stock_status`）。
- 分数：`_score_values` 按 `model_id.output_name` 精确取两行，**不经过** enabled 列配置过滤。
- 无后台广播任务：接口按需构建一帧即返回。

## 4. 前端

- 页面：`frontend/app/board/seal-risk/page.tsx`（列：名称 / 代码 / 触板时间 / 封板时间 /
  封板概率 / 炸板率 / 状态 / 当前价 / 涨幅）。
- 数据源：页面内 `useEffect` 一次性 `fetch(`${API_BASE}/board/seal-risk`)`（无 EventSource、无轮询）。
- 入口：看板页标题栏「封板风险 →」按钮（`frontend/app/board/page.tsx`）。

## 5. 不做的事

- 不做历史交易日下拉（`model_score_latest` 只有最新值、封板状态未落库）；
- 不做 SSE / 轮询 / 自动刷新，不做列排序交互（静态展示）；
- 不改 Runner 输入集（页面名单与「距涨停 ≤3%」候选集解耦）；
- 不额外加一字板判断（沿用盘中表口径）。

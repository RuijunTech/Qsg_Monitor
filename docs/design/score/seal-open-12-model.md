# 炸板模型（12 特征 `seal_open.pkl`）

2026-12-03 接入，2026-12-07 换成 30 特征，**2026-12-09 换成 12 特征**（同日换因子
信号：`limitup_break_feats` → `limitup_seal_break_feats`）。产出看板动态列 **炸板率**
（`seal_open.seal_open_prob`）。

> **2026-12-09 起停跑（`enabled=0`）**：`model_registry.model_id='seal_open'` 与
> `board_model_column.column_key='seal_open.seal_open_prob'` 均已停用，Runner
> 不再加载 `seal_open.pkl`、不再出分，`/board` 也不再有「炸板率」列。
> 权重/代码/因子 `.so` 全部保留，重新启用见 §注册 / 停跑。

## 组成

| 部分 | 位置 | 说明 |
|---|---|---|
| 权重 | `pkl/seal_open.pkl` → `service/models/seal_open/v1/model/seal_open.pkl` | XGBoost 二分类，`num_feature=12` |
| 模型入口 | `service/app/models/seal_open.py` | `load_model(dir) → predict(rows, trade_date)`，MultiRunner 新式契约 |
| 特征规格 | `service/app/score/seal_open/` | 12 列顺序 = 训练 CSV 列序；`feature_map.csv` 随 bundle 放置 |
| 因子信号 | `score_so/1204/seal_open.so` | `Signal::name() = limitup_seal_break_feats`，emit 12 个值 |
| 字段清单 | `service/models/seal_open/v1/model/feature_map.csv` | 模型列名 / 共享内存字段 / 信号名，逐行随 bundle 部署 |

输出：`seal_open_prob ∈ [0,1]` = 正类概率（封板被打开 / 炸板），看板按 `prob`
格式化（0.0321 → 3.2%），label = **炸板率**。

## 12 列特征（索引 = 模型输入顺序）

> 列序 = `service/app/score/seal_open/feature_map.py::FEATURE_ORDER` = 训练 CSV 列序
> = bundle 内 `feature_map.csv` 行序。**第 9 列 `f_seal_amt` 是信号主值**：
> `SignalData::scalar` 把键固定写成 `value`，所以 shm 里的取值键是
> `limitup_seal_break_feats.value`（`_group_by_symbol` 还会落一个裸
> `limitup_seal_break_feats` 别名），其余列的键就是 `limitup_seal_break_feats.<列名>`。
> 映射规则集中在 `feature_map.FIELD_OVERRIDES`。

| 索引 | 模型列名 | shm 字段 | 口径（按字段名，确切公式以因子实现为准） |
|---:|---|---|---|
| 0 | `f_trade_amt_60s_ratio_seal_log` | 同名 | log(过去 60 秒成交额 / 封单额) |
| 1 | `f_trade_amt_300s_ratio_seal_log` | 同名 | log(过去 300 秒成交额 / 封单额) |
| 2 | `f_seal_amt_log` | 同名 | log(封单额) |
| 3 | `f_seal_max_since_touch_ratio` | 同名 | 触板以来最大封单额 / 当前封单额 |
| 4 | `f_cum_trade_amt_ratio_seal` | 同名 | 触板以来累计成交额 / 封单额 |
| 5 | `f_bid_concentration` | 同名 | 买盘集中度（前排买量占比） |
| 6 | `f_ord_buy_cancel_ratio` | 同名 | 买单撤单量 / 买单委托量 |
| 7 | `f_ask_present` | 同名 | 卖一是否有量（0/1） |
| 8 | `f_since_open_min` | 同名 | 开盘至今分钟数 |
| 9 | `f_seal_amt` | **`value`** | 当前封单额（信号主值） |
| 10 | `f_pre_amt` | 同名 | 触板前成交额 |
| 11 | `f_vol_60s` | 同名 | 过去 60 秒成交量 |

## 数据流

```
seal_open.so ──(因子宿主 qsg-signal-live)──▶ $QSG_FACTOR_SEGMENT   （limitup_seal_break_feats.*）
                                   │
             MultiRunner（5s/轮）──┤ 池 ∩ 因子覆盖 → 12 维 → XGBoost
                                   ▼
                       分数段 v2 ──▶ model_score_latest
                                   ▼
                     看板 model_values["seal_open.seal_open_prob"]
```

`.so` 放在 `QSG_SIGNAL_LIVE_SIGNALS_LIVE` 指向的目录（当前 `score_so/1204`）即被
目录扫描自动加载，无需逐个登记；**换 `.so` 后需重启 `qsg-signal-live`**（扫描只在
启动时做一次）。因子链已合并为单链，`seal_open` 与 `limit_up_v3` 读同一个因子段。
Runner 显式映射如下（未列出的模型也会落到默认段，但显式写可防段名调整后漏映射）：

```dotenv
QSG_MODEL_FACTOR_SEGMENT=limit_up_v3=qsg_factors_live_step1,seal_open=qsg_factors_live_step1
```

## 换版（2026-12-09）

1. 权重与 `.so` 一起换（**必须成对**：booster 无特征名，只按位置取列）：
   - `pkl/seal_open.pkl` → `service/models/seal_open/v1/model/seal_open.pkl`
   - `score_so/1204/seal_open.so`（位置不变，重启 `qsg-signal-live`）
2. 重新生成 bundle 映射表（列序随代码规格，不手抄）：

   ```bash
   cd service
   .venv/bin/python - <<'PY'
   import csv
   from app.score.seal_open import SPECS, SIGNAL, MAP_FILENAME
   out = f"models/seal_open/v1/model/{MAP_FILENAME}"
   with open(out, "w", encoding="utf-8", newline="") as fh:
       w = csv.writer(fh)
       w.writerow(["序号", "模型列名", "对应因子名称", "信号名"])
       for i, s in enumerate(SPECS, 1):
           w.writerow([i, s.name, s.field, SIGNAL])
   PY
   ```

3. Runner 重启后生效（`model_registry.expanded_path` 没变，**不需要**重跑注册脚本）。
4. 换 `.so` 时确认旧信号名已消失：`strings score_so/1204/seal_open.so | grep limitup_`，
   只剩 `limitup_seal_break_feats`（两份信号会出两套列）。

加载期自检会把事故挡在出分前：`num_feature` 必须 12、特征名 `huaxin_v1_0..11`
逐位一致、bundle 映射表的「模型列名」「对应因子名称」与代码规格逐行一致。

## 注册 / 停跑

```bash
cd service
.venv/bin/python scripts/register_seal_open_model.py --db data/immutablev2.db
# 临时停跑：--disable-model（列同时置 enabled=0）
.venv/bin/python scripts/register_seal_open_model.py --db data/immutablev2.db --disable-model
```

脚本先做加载校验（特征数 12、特征名、bundle 映射表逐行一致），再 UPSERT
`model_registry` + `board_model_column`。幂等；盘中改 `model_version`
会被 Runner D16 守护拒绝，启停/新增下一轮 registry 刷新生效。

> 列的启停只看 `board_model_column`，`BOARD_READ_CACHE_TTL`（默认 30s）后生效；
> 重新执行上面的注册脚本会按 `--disable-model` 重置该列的 `enabled`（不带该参数 = 1）。

### 当前状态：已停跑（2026-12-09）

停跑只改 `immutable_db` 里的两行配置，不动代码、不删权重（`pkl/seal_open.pkl`、
`service/models/seal_open/v1/model/` 都在）：

```sql
-- 停跑（Runner 下一轮 registry 刷新 ≤60s 生效：模型从 _specs 摘掉，不再推理）
UPDATE model_registry       SET enabled=0 WHERE model_id='seal_open';
UPDATE board_model_column   SET enabled=0 WHERE model_id='seal_open';
-- 恢复
UPDATE model_registry       SET enabled=1 WHERE model_id='seal_open';
UPDATE board_model_column   SET enabled=1 WHERE model_id='seal_open';
```

只想隐藏列、模型照常出分（供 `/board/seal-risk`）时，就单独把
`board_model_column.enabled` 置 0，`model_registry` 保持 1。

停跑后的口径变化：

- Runner 只剩 `limit_up_v3` 一个模型（`/dev/shm/qsg_scores_v2.status.json` 的
  `models` 里不再有 `seal_open`）；
- `/board` 的「炸板率」列随 `board_model_column.enabled=0` 消失（`BOARD_READ_CACHE_TTL`
  后生效），前端无需改代码；
- `model_score_latest` / `model_score_close` 里**历史 seal_open 行仍在**（不自动删），
  停跑当日的行会停在最后一轮的值；`/board/seal-risk` 读 `model_score_latest`
  且**不经过** enabled 列过滤，所以该页「炸板率」会显示停跑前的旧值（要显示 `-`
  就按 `trade_date` + `model_id='seal_open'` 删行）；
- 因子宿主里的 `score_so/1204/seal_open.so`（`limitup_seal_break_feats`）是否还喂
  与 pkl 模型无关：那是启动命令 `--signal` 列表决定的，停模型不影响它。

## 缺失与降级

- 12 列全部来自同一支 `.so`，**取不到 = NaN，不填 0**（XGBoost 原生缺失语义）。
- 单行非空特征 < `QSG_SEAL_OPEN_MIN_COVERAGE`（默认 0.3）→ **不出分**，看板显示 `-`。
  避免信号没接上时把 `base_score` 常数当成预测写进看板。
- 模型失败/超时只作废该模型本轮，不影响 `limit_up_v3` 等其它模型。

## 前端

无需前端代码：看板列由 `board_model_column` 驱动（D18），
`seal_open.seal_open_prob` 会自动作为模型列插入（format=`prob`，label=炸板率）；
停跑期间该行 `enabled=0`，列自然不出现（`frontend/app/board/page.tsx` 里另有一个
`HIDDEN_COLUMN_KEYS` 兜底，列被重新启用也不会回到看板）。

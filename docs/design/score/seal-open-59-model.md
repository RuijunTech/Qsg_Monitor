# 炸板模型（59 特征 `seal_open.pkl`）

2026-12-03 接入。产出看板动态列 **炸板率**（`seal_open.seal_open_prob`）。

## 组成

| 部分 | 位置 | 说明 |
|---|---|---|
| 权重 | `pkl/seal_open.pkl` → `service/models/seal_open/v1/model/seal_open.pkl` | XGBoost 二分类，`num_feature=59` |
| 模型入口 | `service/app/models/seal_open.py` | `load_model(dir) → predict(rows, trade_date)`，MultiRunner 新式契约 |
| 特征规格 | `service/app/score/seal_open/` | 59 列顺序 = 训练 CSV 列序；`feature_map.csv` 随 bundle 放置 |
| 因子信号 | `score_so/1130/seal_open_v2.so` | `Signal::name() = hx_limit_up_watch_v2`，emit 59 字段 |
| 字段清单 | `score_so/1130/seal_open_feature_map.csv` | 审计用（列序/信号名的仓库内副本） |

输出：`seal_open_prob ∈ [0,1]` = 正类概率（封板被打开 / 炸板），看板按 `prob`
格式化（0.0321 → 3.2%），label = **炸板率**。

## 数据流

```
seal_open_v2.so ──(因子宿主 qsg-signal-live)──▶ $QSG_FACTOR_SEGMENT   （hx_limit_up_watch_v2.*）
                                   │
             MultiRunner（5s/轮）──┤ 池 ∩ 因子覆盖 → 59 维 → XGBoost
                                   ▼
                       分数段 v2 ──▶ model_score_latest
                                   ▼
                     看板 model_values["seal_open.seal_open_prob"]
```

`.so` 放在 `QSG_SIGNAL_LIVE_SIGNALS_LIVE` 指向的目录（当前 `score_so/1130`）即被
目录扫描自动加载，无需逐个登记。Runner 必须把 `seal_open` 映射到同一个因子段：

```dotenv
QSG_MODEL_FACTOR_SEGMENT=limit_up_v3=qsg_factors_live_step1,seal_open=qsg_factors_live_step1
```

## 注册 / 停跑

```bash
cd service
.venv/bin/python scripts/register_seal_open_model.py --db data/immutablev2.db
# 临时停跑：--disable-model（列同时置 enabled=0）
```

脚本先做加载校验（特征数 59、特征名 `huaxin_v1_0..58`、bundle 映射表逐行一致），
再 UPSERT `model_registry` + `board_model_column`。幂等；盘中改 `model_version`
会被 Runner D16 守护拒绝，启停/新增下一轮 registry 刷新生效。

## 缺失与降级

- 59 列全部来自同一支 `.so`，**取不到 = NaN，不填 0**（XGBoost 原生缺失语义）。
- 单行非空特征 < `QSG_SEAL_OPEN_MIN_COVERAGE`（默认 0.3）→ **不出分**，看板显示 `-`。
  避免信号没接上时把 `base_score` 常数当成预测写进看板。
- 模型失败/超时只作废该模型本轮，不影响 `limit_up_v3` 等其它模型。

## 前端

无需前端代码：看板列由 `board_model_column` 驱动（D18），
`seal_open.seal_open_prob` 会自动作为模型列插入（format=`prob`，label=炸板率）。

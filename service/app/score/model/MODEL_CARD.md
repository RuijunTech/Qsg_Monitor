# limit_up 模型包说明（Model Card）

> 由 `package_model.py` 自动生成，与 `manifest.json` 同源。

## 输入

- **发布件内置预处理**：可直接传入原始因子表（`factors_*.csv` schema：date/symbol + 8×ts_event + 65 数值字段），内部丢弃 ts_event 并构造 12 个交叉特征。
- 若只传特征矩阵：`77` 个工程特征，列顺序须与 `manifest.json` 的 `input.feature_names` 一致。

## 输出

| 列 | 含义 |
|----|------|
| `prob_limit_close` | 封板概率，5 折分类模型概率均值，[0,1] |
| `next_open_to_limit_gain` | 次日涨幅分，[0,100]，越高表示次日开盘溢价越强 |
| `next_open_to_limit_rank` | 每日截面排名分，[0,100]，日内等间隔铺开 |

涨幅映射：`gain = clip(((ratio-1)*100 - lo) / (hi - lo) * 100, 0, 100)`，其中 `lo=-26.5455`、`hi=30.9330`（训练集 `(ratio-1)*100` 的 min/max）。

> `next_open_to_limit_rank` 在同一交易日内是 `next_open_to_limit_gain` 的**单调变换**（日内秩相关恒为 1.0），只把高度集中的分数摊成等间隔刻度，不改变排序、不代表新的信号。跨交易日不可比（每天的最高分都是接近 100）；输入不含 `date` 时退化为全量排名。

## 推荐筛选阈值（覆盖率约 60%）

| 指标 | 值 |
|------|----|
| threshold | 0.7356 |
| coverage | 0.5950 |
| precision | 0.7990 |
| 命中样本 | 7344 / 12343 |

> 输出仍是概率，此阈值仅作“高置信筛选线”，不新增输出列。对照 0.5 阈值 precision=0.7657，60% 覆盖率下精度提升 0.0333。

## CV 指标（5 折 OOF）

| 任务 | 指标 |
|------|------|
| 分类 | accuracy 0.7590、f1_macro 0.4484、auc_roc 0.5834（多数类 0.7648） |
| 回归 | rmse 0.0563、mae 0.0407、pearson 0.3648 |


# Qlib 多模型预测迁移实施说明

> 目标：把现有 Qlib 内存预测能力迁移到目标程序，支持多个模型独立配置、分别预测，并按模型保存结果。  
> 本方案不依赖任何本机绝对路径，也不要求目标机器存在原始预测脚本。

## 1. 实施原则

- 不复制原预测程序的整体主循环，而是把核心预测能力改造成模型适配器。
- 使用目标程序已有的 `MultiRunner` 负责多模型调度。
- 每个模型具有独立的 `pipeline.yaml` 和模型权重。
- 模型直接从内存 DataFrame 预测，不访问 Qlib 磁盘行情目录。
- 不写中间 CSV、Parquet 文件。
- 因子列从 YAML 动态读取，不在 Python 中写死因子名。
- 单模型加载失败、缺因子、推理异常或超时，不影响其他模型。

## 2. 总体架构

```text
共享内存因子快照
        ↓
MultiRunner
        ├── 模型 A → qlib_model_a.score
        ├── 模型 B → qlib_model_b.score
        └── 模型 C → qlib_model_c.score
        ↓
分数共享内存 v2
        ↓
model_score_latest
        ↓
board_model_column 动态看板列
```

模型列表不写在代码中，由 `model_registry` 注册表决定。

## 3. 新增文件

在目标程序中增加：

```text
service/app/models/__init__.py
service/app/models/qlib_pipeline.py
service/scripts/register_qlib_model.py
service/tests/test_qlib_pipeline_model.py
service/tests/test_qlib_pipeline_multi.py
```

其中 `qlib_pipeline.py` 是共用适配器，所有 Qlib 模型共用这一份代码。

## 4. 模型目录规范

每个模型独立使用一个目录：

```text
service/models/<model_id>/<version>/
├── pipeline.yaml
└── model.pkl
```

示例：

```text
service/models/qlib_lgb_a/v1/
├── pipeline.yaml
└── model.pkl

service/models/qlib_lgb_b/v1/
├── pipeline.yaml
└── model.pkl
```

权重文件名统一为 `model.pkl`。

`artifacts.zip` 不是必需输入，也不需要 `--artifact` 参数。只有压缩包中确实包含模型权重时才有意义。

## 5. 适配器入口

适配器固定提供：

```python
def load_model(model_path: str) -> QlibPipelineModel:
    ...
```

`MultiRunner` 会传入：

```text
service/models/<model_id>/<version>/model
```

适配器根据该路径加载：

```text
同目录/pipeline.yaml
同目录/model.pkl
```

模型对象必须实现：

```python
def predict(
    self,
    rows: list[dict],
    trade_date: int,
) -> list[dict]:
    ...
```

返回格式：

```python
[
    {"ts_code": "600001.SH", "score": 0.0123},
    {"ts_code": "600002.SH", "score": -0.0045},
]
```

## 6. 模型加载阶段

加载阶段完成以下工作：

1. 读取并校验 `pipeline.yaml`。
2. 从 `stages.factors[].fields` 动态提取输入因子。
3. 去掉因子表达式前面的 `$`。
4. 按 YAML 顺序去重。
5. 加载可信的 `model.pkl`。
6. 校验对象具有 `predict()`。
7. 校验模型已经训练。
8. 禁止在实时预测链路中调用 `fit()`。

模型每轮复用，不重复加载权重。

代码中不能出现写死因子：

```python
"dfzq_arpp__rust"
```

更换因子时只修改 `pipeline.yaml`。

## 7. pipeline.yaml 要求

每个文件只配置一个运行模型：

```yaml
stages:
  factors:
    - name: published_factor
      fields:
        - "$factor_a"
        - "$factor_b"

  models:
    - name: lgb
      class: LGBModel
      module_path: qlib.contrib.model.gbdt
```

训练区间可以保留，但实时预测不使用：

```yaml
dataset:
  segments:
    train: ["2025-03-03", "2025-03-14"]
    valid: ["2025-03-17", "2025-03-21"]
    test: ["2025-03-24", "2025-03-31"]
```

实时预测时，所有输入行统一使用当前 `trade_date`，调用：

```python
model.predict(dataset, segment="all")
```

不要求当天日期落在 `test` 区间。

## 8. DataFrame 构造规则

YAML 中：

```yaml
fields:
  - "$factor_a"
  - "$factor_b"
```

对应 DataFrame：

```text
                        factor_a  factor_b
datetime    instrument
2026-10-21  600001.SH      1.23      4.56
2026-10-21  600002.SH      2.34      5.67
```

规则如下：

- 索引必须是 `(datetime, instrument)` 两级索引。
- `datetime` 使用当前交易日期。
- `instrument` 使用股票代码 `ts_code`。
- 列名和顺序严格来自 YAML。
- 每个模型只读取自己 YAML 声明的列。
- 缺失因子不做 0 填充。
- 不访问 `qlib.init(provider_uri=...)`。
- 不读写中间 CSV 或 Parquet。

## 9. 共享内存列名匹配

按同名直接匹配：

### value 字段

共享内存：

```text
signal = factor_a
values = [["value", 1.2]]
```

可用列名：

```text
factor_a
```

YAML 写法：

```yaml
fields: ["$factor_a"]
```

### 普通字段

共享内存：

```text
signal = factor_a
values = [["price", 1.2]]
```

可用列名：

```text
factor_a.price
```

YAML 写法：

```yaml
fields: ["$factor_a.price"]
```

不做模糊匹配、不自动改列名、不补零。

如果某个模型要求的任一因子在当前截面中缺失，仅该模型本轮失败，其他模型继续运行。

## 10. LABEL0 和 close

使用已训练模型预测时，不需要：

- `LABEL0`
- `close`

它们只用于训练或计算标签，不是预测输入。

`factor_dependencies` 可以保留，用于记录因子来源，但实时预测由共享内存提供实际值。

## 11. 模型注册

每个模型在 `model_registry` 注册一行，`model_id` 必须唯一，且：

- 非空；
- 不含 `.`；
- 长度小于 24 字节。

示例：

```text
model_id:       qlib_lgb_a
model_version:  v1
display_name:   模型 A
expanded_path:  qlib_lgb_a/v1
entry:          app.models.qlib_pipeline:load_model
input_factors:  ["factor_a", "factor_b"]
timeout_s:      4
enabled:        1
```

第二个模型：

```text
model_id:       qlib_lgb_b
model_version:  v1
display_name:   模型 B
expanded_path:  qlib_lgb_b/v1
entry:          app.models.qlib_pipeline:load_model
input_factors:  ["factor_c"]
timeout_s:      4
enabled:        1
```

`input_factors` 应由注册脚本从 YAML 自动提取。

## 12. 注册脚本

建议增加：

```text
service/scripts/register_qlib_model.py
```

使用方式：

```powershell
python scripts/register_qlib_model.py `
  --db service/data/immutable.db `
  --bundle service/models/qlib_lgb_a/v1 `
  --model-id qlib_lgb_a `
  --model-version v1 `
  --display-name "模型 A"
```

脚本负责：

1. 校验目录、YAML 和权重文件；
2. 从 YAML 提取因子列表；
3. 校验模型可以加载；
4. 写入或更新 `model_registry`；
5. 写入对应的 `board_model_column`；
6. 不修改其他模型。

每个模型的看板列：

```text
column_key:    qlib_lgb_a.score
model_id:      qlib_lgb_a
output_name:   score
label:         模型 A 预测
display_order: 100
format:        float:6
enabled:       1
```

## 13. 预测结果保存

模型结果最终写入：

```text
model_score_latest
```

主键：

```text
(trade_date, ts_code, model_id, output_name)
```

因此不同模型不会互相覆盖：

```text
20261021, 600001.SH, qlib_lgb_a, score
20261021, 600001.SH, qlib_lgb_b, score
```

同一交易日、同一模型重复预测时更新最新值；不同交易日分别保留。

模型失败时本轮不写结果，不构造 0 分或伪结果。

## 14. 多模型执行流程

现有 `MultiRunner` 负责：

1. 从 `model_registry` 读取所有启用模型；
2. 每个模型加载自己的 `pipeline.yaml` 和 `model.pkl`；
3. 所有模型使用同一份因子快照；
4. 线程池并行调用各模型；
5. 每个模型按自己的因子列表选择输入列；
6. 每个模型单独处理异常和超时；
7. 按 `model_id + output_name` 写入分数段。

无需另写一个多模型主程序。

## 15. 依赖

在目标程序的依赖配置中加入：

```toml
"pyqlib==0.9.7",
"lightgbm==4.7.0",
"PyYAML>=6.0",
```

建议固定 `pyqlib` 和 `lightgbm` 版本，因为模型权重通过 pickle 保存，版本不一致可能导致加载失败。

使用国内镜像安装：

```powershell
python -m pip install -U pip `
  -i https://pypi.tuna.tsinghua.edu.cn/simple

python -m pip install -e ".[dev]" `
  -i https://pypi.tuna.tsinghua.edu.cn/simple
```

## 16. 测试要求

必须覆盖：

1. 因子完全从 YAML 动态读取；
2. 修改 YAML 因子名后无需修改 Python；
3. 两个模型使用不同因子，分别产生独立结果；
4. 两个模型使用相同因子，结果仍按 `model_id` 隔离；
5. 一个模型缺因子时只失败该模型；
6. 一个模型预测异常或超时时不影响其他模型；
7. 已训练模型不会调用 `fit()`；
8. 模型文件损坏时只影响当前模型；
9. `model_score_latest` 中存在每个模型的独立记录；
10. 看板能显示每个模型的新增列；
11. 使用真实 Qlib 模型权重做一次内存预测 smoke test；
12. 全程不访问 Qlib 磁盘行情目录。

测试命令：

```powershell
cd service
python -m pytest tests/test_qlib_pipeline_model.py `
  tests/test_qlib_pipeline_multi.py `
  tests/test_multi_runner.py -q
```

## 17. 部署步骤

1. 更新代码，增加 Qlib 适配器和注册脚本。
2. 更新并安装依赖，使用国内镜像。
3. 为每个模型建立：

```text
service/models/<model_id>/<version>/
├── pipeline.yaml
└── model.pkl
```

4. 确认 YAML 因子名与共享内存展开后的列名一致。
5. 逐个执行模型注册脚本。
6. 重启 MultiRunner 和 FastAPI 消费者。
7. 检查多模型打分状态接口。
8. 查询 `model_score_latest`，确认每个模型都有独立结果。
9. 检查看板中是否出现每个模型对应的动态列。

## 18. 最终结论

- 多模型由现有 `MultiRunner` 调度，不需要另写调度主程序。
- 每个模型使用自己的 `pipeline.yaml` 和 `model.pkl`。
- 因子名和顺序从 YAML 动态解析，不能写死。
- 预测数据来自内存 DataFrame，不访问 Qlib 磁盘数据。
- 不需要 `LABEL0` 和 `close` 即可预测。
- `artifacts.zip` 不是必需文件。
- 每个模型的预测值通过 `model_id` 和 `output_name` 隔离保存。
- 单模型失败不会影响其他模型。
## 19. 实施决策（2026-10-21 与实现方确认）

本节记录实施前的确认结论，覆盖上文未明确或与现有代码冲突之处。

### 19.1 结构（Q1/Q7）

- **入口采用完整模块路径**：`entry: app.models.qlib_pipeline:load_model`，
  bundle **不放任何 `.py`**（代码在 `service/app/models/qlib_pipeline.py`，随服务发版）。
- **bundle 必须多一层 `model/` 子目录**：`<models_root>/<model_id>/<version>/model/{pipeline.yaml, model.pkl}`
  —— 现有 `ModelAdapter` 固定以 `factory(<version>/model)` 调用，与 `limit_up_v1` 的
  `v1/model/` 布局一致，不改框架代码。
- 适配器模块**必须无状态**（加载器会重复导入它），qlib/lightgbm 不直接 import
  （unpickle 权重时自动导入），未注册 Qlib 模型的环境零依赖零开销。

### 19.2 因子范围（Q2）

- 首批**只允许引用现有 8 因子**的列（`factor` 或 `factor.field`）；
  注册脚本校验，引用新因子直接拒绝注册——新因子需单独立项（含实时链路加 `.so`
  与日终目录补齐）。

### 19.3 日终链路（Q3）

- 日终重算（issue #58）复用同一 `model_registry`。若某模型登记的
  `input_factors` 在**日终因子段列集**中缺失，close 链路**自动跳过该模型**
  （日志一行，不算失败、不触发重试、不写该模型当日行）。
  该方案让 `input_factors` 从“仅登记”变成第一个真实用途；未登记
  `input_factors` 的模型照常参与。

### 19.4 输出（Q4/Q5）

- 输出名固定 `score`，值为**模型原始预测值**（不做归一化）；
  看板列 label 默认「<display_name> 原始预测值」，避免与 `limit_up_v1.score`
  的 0–100 截面排名分混淆。
- 健壮性四条（必做）：
  1. 适配器按行做 `isfinite` 过滤（NaN/Inf 行跳过）——NaN 落 SQLite 会静默变
     NULL，Inf 会让 `seal_prob < 阈值` 恒假从而绕过看板准入门槛；
  2. 分数段写入层（`ScoreWriterV2.append`）加框架级防御：非有限值拒绝写入并
     报错（该模型本轮作废，其他模型不受影响）；
  3. 注册脚本强制 `admission_output` 为空——原始预测值不参与准入门槛；
  4. `predict` 允许返回**行子集**：缺结果行不写、不补 0、不算模型失败。
- `input_factors` 由注册脚本从 YAML 自动提取，存**完整列名**（含 `signal.field`）。

### 19.5 依赖与注册（Q6）

- 依赖放在可选组：`pip install -e ".[qlib]"`（`pyqlib==0.9.7` +
  `lightgbm==4.7.0`，pickle 权重对版本敏感，固定版本）。
- 注册脚本：`service/scripts/register_qlib_model.py`，UPSERT
  `model_registry` + `board_model_column`（`column_key=<model_id>.score`，
  `format=float:6`）；盘中改 `model_version` 会被 D16 守护拒绝，需重启 Runner。

## 20. 已知限制：适配器只覆盖 DataFrame-in 模型（issue #60）

当前适配器把 `model.pkl` 反序列化后，用 `_MemoryDataset` 提供**单层因子 DataFrame**
调用 `predict(dataset, segment="all")`。这决定了支持范围：

| 档位 | 模型 | 状态 |
|---|---|---|
| ✅ | `LGBModel` / `XGBModel` / `CatBoostModel` / `GBDTModel` | 可用（树模型不需要特征预处理） |
| ⚠️ | `LinearModel` 及任何训练时用了 processor（标准化/中性化）的模型 | **能跑但会静默算错**：qlib 的 processor 在 `DataHandlerLP` 里，不在 `model.pkl` 里，推理时缺失且不报错 |
| ❌ | 深度模型（DNN/ALSTM/GRU/LSTM/Transformer/TFT/TabNet）与 DDG-DA/DEnsemble | 不可用：`predict` 需要多层列组/handler/`qlib.config` |

**为什么测试发现不了**：现有测试用 `FakeModel`（期望值与实际值同源），注册阶段
的加载校验只能证明“能反序列化且有 predict”，静默偏差不触发行数、看板、NaN 防御、
准入门槛或日终链路的任何告警。

**处理方向**（详见 [#60](https://github.com/huajun1983/Qsg_Monitor/issues/60)）：

1. `pipeline.yaml` 声明 `infer.input_mode` / `infer.processors`，加载时 fail-fast；
2. bundle 携带 `parity_sample.json` 金标准样本，注册脚本与单测做数值对拍；
3. 每接入一个新模型族，用离线 handler 做一次参考对拍。

在 #60 落地前，**只应注册树模型类（✅ 档）**；线性/深度模型请勿注册。

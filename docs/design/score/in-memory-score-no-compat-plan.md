# 进程内打分改造计划（历史方案，已废止）

> **状态：superseded（已废止，2026-10-18）**
>
> 本文保留为历史设计和迁移记录，不得作为当前开发依据。
>
> 当前实现设计见：
> [`docs/design/score/scoring-runtime-version-switch-design.md`](scoring-runtime-version-switch-design.md)
>
> 当前方案不再把打分放在 FastAPI 进程内执行，也不再删除独立 Runner。正式和候选 Python 算法均由独立 Runner 进程运行；因子 `.so` 由因子进程加载；版本切换、验证、确认、回滚和任务状态以 SQLite 为准。

- 日期：2026-10-10
- 历史状态：已按当时方案重新实现（2026-10-10；不代表当前方案）
- 范围：`service/app/score`、`service/app/quote/signal_ingest.py`、`strategy_score` 写读链路

## 1. 背景与目标

当前打分链路是：

```text
SignalIngestManager
  → spawn 独立进程 python -m app.score.worker
  → worker 读因子共享内存
  → worker import pyz 解包后的 limit_up
  → worker 写 strategy_score
```

模型代码与模型文件已手动解压到：

```text
service/app/score/limit_up/
service/app/score/model/
```

目标是改成：

```text
SignalIngestManager
  → 读因子共享内存到 factor_store
  → service 进程内直接调用 ScoreEngine
  → import 本地解压的 app.score.limit_up
  → 写 strategy_score
```

核心目标：

1. 不再启动打分子进程。
2. 不再依赖 `limit_up.pyz` 路径。
3. 直接使用本地解压后的模型代码和模型文件。
4. 保持看板通过 `strategy_score` 读取 `score / seal_prob` 的产品契约。
5. 为后续因子扩容、算法替换、多模型版本预留接口。

## 2. 修改原则

- 打分只在 FastAPI service 进程内执行。
- 模型只从本地解压目录加载。
- 不保留 score worker 兼容路径。
- 不保留 pyz 加载逻辑。
- 不保留旧 CLI。
- 不考虑以下旧机制：

  - `limit_up.pyz`
  - `QSG_SCORE_PYZ`
  - `python -m app.score.worker`
  - score worker 独立进程
  - score worker 崩溃重启逻辑
  - worker CLI 参数兼容

保留当前产品输出契约：`strategy_score` 表的 `score / seal_prob`。

### 2.1 已确认决策（2026-10-10）

| # | 决策 |
|---|---|
| D1 | `ScoreEngine` 是“策略计算任务耦合进 FastAPI service 进程”的执行形态；该 service 实例必须与 hlib / 聚合层共享内存同 ECS。这不是所有 Qsg_Monitor 服务实例的通用部署方式。见 ADR-0003。 |
| D2 | 当前只有一个策略 `limit_up_v1`，6 张看板表共用该策略分数；不伪造 6 个表级 `strategy_id`。board 契约同步改为单策略口径。 |
| D3 | 第一版仍以 `strategy_score` SQLite 表作为看板与历史回放的稳定输出；“进程内函数”指调用方式，不改变结果存储契约。 |
| D4 | 截面排名 universe = 当前因子表中 65 个必需原始列齐全的标的；缺因子标的计入 incomplete，不参与排名。 |
| D5 | board pool 为空集时不预测、不落库，等待下一轮 snapshot 表就绪后再触发。 |
| D6 | 轮询顺序为先更新 board snapshots，再执行 score，避免 score 使用上一拍 pool。 |
| D7 | service 启动后后台预加载模型；加载失败只降级打分链路，不让 FastAPI 启动失败；盘中按打分周期重试。 |
| D8 | 模型运行中推理失败按 `QSG_SCORE_INTERVAL` 周期重试，记录 last error / failed count / last success，不做指数退避和永久降级。 |
| D9 | live 与 replay 必须走同一条 `factor_store → ScoreEngine → strategy_score` 路径；只允许调度节奏不同，不允许打分逻辑分叉。 |
| D10 | 本次不引入多算法 registry、配置切换或并行输出；只保留 `ScoringAlgorithm` 接口与 `LimitUpAlgorithm` 实现。 |
| D11 | 历史 `strategy_id=""` 数据保留、不迁移、不做兼容读取；新读取明确过滤 `strategy_id='limit_up_v1'`。 |

## 3. 目标目录结构

```text
service/app/score/
├─ __init__.py
├─ types.py          # 输入/输出模型
├─ features.py       # factor_store → 模型输入行
├─ algorithm.py      # 打分算法接口 + limit_up 实现
├─ repository.py     # strategy_score 写库与 board pool 查询
├─ engine.py         # 进程内编排：取因子 → 打分 → 落库
├─ limit_up/         # 手动解压后的模型代码
└─ model/            # manifest + xgboost 模型文件
```

直接删除：

```text
service/app/score/worker.py
service/tests/test_score_worker.py
```

## 4. 类型契约

新增 `service/app/score/types.py`：

```python
@dataclass(frozen=True)
class ScorePrediction:
    symbol: str
    score: float
    seal_prob: float


@dataclass(frozen=True)
class ScoreCycleResult:
    rows: int
    incomplete: int
    written: int
    predictions: tuple[ScorePrediction, ...]
    elapsed_ms: float
```

后续算法扩展时可以继续增加：

```python
rank: int | None
model_version: str
feature_version: str
details: Mapping[str, float]
```

第一版只保留当前必需字段，避免过早复杂化。

## 5. 特征组装模块

新增 `service/app/score/features.py`，从旧 worker 迁移纯函数，但不保留 worker：

```python
_field()
is_placeholder()
parse_default_missing()
build_rows()
```

职责：

1. 接收 `factor_store` 的最新因子帧。
2. 按 `symbol` 聚合多个 signal。
3. 根据模型 required columns 生成：

```python
{
    "date": 20261010,
    "symbol": "600000.SH",
    "auction_metrics_0920.value": ...,
    "limit_up_amount.amount": ...,
}
```

4. 处理：

- 缺字段
- 无法转 float
- `0` 是否为占位
- 缺失默认值

接口为后续因子扩容预留：

```python
required_cols: Sequence[str]
default_missing: Mapping[str, float]
placeholder_zero: Container[str]
```

不把 65 个列名硬编码在特征组装器里。

## 6. 算法接口

新增 `service/app/score/algorithm.py`：

```python
class ScoringAlgorithm(Protocol):
    strategy_id: str
    version: str

    def required_factors(self) -> list[str]:
        ...

    def score(
        self,
        rows: list[dict],
        trade_date: str,
    ) -> list[ScorePrediction]:
        ...
```

当前实现：

```python
class LimitUpAlgorithm:
    strategy_id = "limit_up_v1"
    version = "1"
```

内部流程：

1. import：

```python
from .limit_up.predict import get_model
from .limit_up.preprocess import CROSS_FEATURE_NAMES
```

2. 计算原始因子列：

```python
required = [
    c for c in model.feature_names
    if c not in CROSS_FEATURE_NAMES
]
```

3. 调用：

```python
model.predict(pd.DataFrame(rows), skip_invalid=True)
```

4. 输出映射：

```text
next_open_to_limit_rank → score
prob_limit_close       → seal_prob
```

后续算法变化时，新增实现类即可，不改 `SignalIngestManager`。

本次已确认不引入：

- 多算法 registry；
- 算法配置切换；
- 多算法并行输出。

当前只保留一个 `LimitUpAlgorithm` 实现；等第二个真实算法出现时再抽象 registry。

## 7. strategy_score 仓储模块

新增 `service/app/score/repository.py`。

提供：

```python
class ScoreRepository:
    def upsert_scores(
        self,
        trade_date: str,
        strategy_id: str,
        predictions: Sequence[ScorePrediction],
    ) -> int:
        ...
```

同时提供：

```python
ScoreRepository.board_pool(trade_date) -> set[str]
```

保持输出：

```text
strategy_score.score
strategy_score.seal_prob
```

### strategy_id 处理

不写空串，改为显式：

```text
limit_up_v1
```

`board.sources.load_strategy_scores()` 改为默认读取：

```text
strategy_id = "limit_up_v1"
```

SQL 条件：

```sql
WHERE trade_date = ? AND strategy_id = ?
```

### 已确认语义

- 当前只有一个策略：`limit_up_v1`。
- 6 张看板表共用该策略分数。
- 不把同一模型复制成 6 份表级 `strategy_id`。
- 历史 `strategy_id=""` 行保留为旧数据事实，不迁移、不删除，新代码不读取。
- 后续多算法并列时再引入 registry；本次只保留单实现接口。

## 8. 进程内 ScoreEngine

新增或重写 `service/app/score/engine.py`：

```python
class ScoreEngine:
    def __init__(
        self,
        algorithm: ScoringAlgorithm,
        features: FeatureBuilder,
        repository: ScoreRepository,
    ):
        ...
```

主方法：

```python
def run_cycle(
    self,
    frames: Sequence[dict],
    trade_date: str,
    pool: set[str] | None = None,
) -> ScoreCycleResult:
```

流程：

```text
frames
→ build_rows()
→ algorithm.score(rows)
→ 全量预测
→ pool 过滤
→ repository.upsert_scores()
→ ScoreCycleResult
```

关键不变式：

```text
next_open_to_limit_rank 是每日截面排名分，
必须全量预测，不能只预测 board pool。
```

ranking universe：

```text
当前因子表中 65 个必需原始列齐全的标的。
```

- 缺因子标的计入 `incomplete`，不参与本轮排名。
- 不用默认值把缺因子标的扩展成全市场排名。
- 预测完成后才按 board pool 过滤写库。
- `pool=set()` 表示 board snapshot 尚未就绪：本轮不预测、不落库。
- `pool=None` 仅用于显式全量调用 / 测试，不作为 service 常规路径。
- 第一版 `run_cycle()` 返回 `ScoreCycleResult` 并可选写库；SQLite `strategy_score` 仍是看板和历史回放的权威输出。

## 9. SignalIngestManager 简化

修改：

```text
service/app/quote/signal_ingest.py
```

### 9.1 删除

删除所有 score worker 相关内容：

```python
_score_proc
_score_restarts
_score_next_retry
_build_score_cmd()
_spawn_score()
_maybe_restart_score()
```

删除配置：

```python
QSG_SCORE_PYZ
```

删除 pause/resume 里的：

```python
score-worker
```

### 9.2 新增状态

```python
self._score_engine: ScoreEngine | None
self._score_model_ready: bool
self._score_model_error: str
self._score_failed_count: int
self._score_last_success_at: float | None
self._score_last_run: float
self._score_signature: int | None
self._score_pool: set[str] | None
self._factor_sync_ok: bool
self._score_factor_generation: int | None
```

### 9.3 启动与模型预加载

静态资源检查只负责快速排除明显缺文件的情况：

```text
app/score/limit_up/predict.py
app/score/model/manifest.json
QSG_SCORE_ENABLED
```

它不能证明 `xgboost` 可导入，也不能证明模型 JSON 可以成功加载。因此 service 启动后必须在后台线程执行一次真正的模型预加载：

```python
if not self._score_ready():
    self._score_degraded = "进程内打分不可用"
else:
    self._score_engine = build_default_score_engine()
    self._model_load_task = asyncio.create_task(self._load_score_model())
```

预加载要求：

1. 在后台线程执行，不阻塞 FastAPI startup。
2. 加载成功后置 `score_ready=True`，并清除模型加载错误。
3. 加载失败后置 `score_degraded="模型加载失败: ..."`，但 **FastAPI service 不启动失败**。
4. 行情链路、因子链路、看板其他字段不受模型加载失败影响。
5. `_run_score()` 在模型未就绪时按 `QSG_SCORE_INTERVAL` 周期重试加载；成功后清除 degraded。
6. 模型加载和推理使用 single-flight 锁，避免同一模型被并发加载或并发推理。

已确认决策（2026-10-10）：

```text
service 启动后后台预加载模型；
加载失败只降级打分链路，不让整个 service 启动失败；
盘中按打分周期重试，并保留明确 degraded / last error 状态。
```

### 9.4 轮询逻辑

```python
await self._poll_quote_ingest()
await self._poll_factors()
await self._update_board_snapshots()
await self._run_score()
```

顺序原因：`_run_score()` 的落库范围依赖 board pool，而 board pool 来自 6 张 snapshot 表；必须先更新 snapshot，再打分，避免使用上一拍 pool。

`_run_score()` 流程：

1. 受 `QSG_SCORE_INTERVAL` 控制，默认 5 秒。
2. 确认最近一次因子同步成功。
3. 读取因子共享内存 signature。
4. 查询 board pool。
5. 从 `factor_store.factors_snapshot()` 原子获取最新因子与 generation。
6. signature、board pool、factor generation 都没变则跳过。
7. 调用 `ScoreEngine.run_cycle()`。
8. 写 `strategy_score`。
9. 输出日志：

```text
表内=N
可打分=N
不完整=N
返回=N
写入=N
耗时=Xms
```

### 9.5 运行失败与重试

模型已加载但盘中推理失败时：

1. 捕获异常，记录 warning。
2. 保存 `last_error` 与 `failed_count`。
3. 保留最近一次成功时间 `last_success_at`。
4. 不影响 quote / factor / board snapshot 链路。
5. 下一轮 `QSG_SCORE_INTERVAL` 直接重试。
6. 第一版不做指数退避，也不因一次失败永久降级。
7. 使用 single-flight 锁，避免上一轮慢推理未结束时下一轮并发进入。

## 10. 生命周期清理

在以下时机清空 `factor_store`：

1. `start()` 重置因子共享内存段时。
2. `qsg-signal-live` 崩溃重启时。
3. 共享内存段重建时。

同时重置：

```python
_score_signature = None
_score_pool = None
_score_factor_generation = None
```

避免旧因子参与下一轮截面排名。

live 与 replay 使用同一条打分路径：

```text
factor_store → ScoreEngine → strategy_score
```

两者只允许输入来源和调度节奏不同，不允许出现第二套模型调用或第二套特征口径。

## 11. 配置修改

保留：

```bash
QSG_SCORE_ENABLED
QSG_SCORE_INTERVAL
QSG_SCORE_DB
```

新增：

```bash
QSG_SCORE_MODEL_DIR
```

默认：

```text
service/app/score/model
```

删除：

```bash
QSG_SCORE_PYZ
```

`.env.example` 同步更新。

## 12. 依赖修改

`service/pyproject.toml` 显式加入：

```toml
xgboost>=2.0
```

理由：

- 以前 xgboost 只在 worker/pyz 环境中需要。
- 现在模型在 service 进程内加载，service 依赖必须完整声明。

## 13. 测试计划

### 13.1 删除

```text
service/tests/test_score_worker.py
```

### 13.2 新增 `service/tests/test_score_features.py`

覆盖：

- 多 signal 按 symbol 聚合。
- 必需列齐全才可打分。
- 缺字段判 incomplete。
- `0` 是合法值。
- `QSG_PLACEHOLDER_ZERO_FIELDS` 生效。
- 缺失默认值生效。
- 因子输入既支持 list，也可内部统一转 dict。

### 13.3 新增 `service/tests/test_score_algorithm.py`

覆盖：

- required factors = 77 - 12 = 65。
- `next_open_to_limit_rank → score`。
- `prob_limit_close → seal_prob`。
- 使用 FakeModel，不依赖真实 xgboost 推理。

### 13.4 新增 `service/tests/test_score_repository.py`

覆盖：

- UPSERT 幂等。
- 冲突时更新 score / seal_prob。
- board pool 六表并集。
- 表不存在时返回空集合。
- 读取与写入都使用显式 `strategy_id='limit_up_v1'`。
- 旧 `strategy_id=""` 行不会被读取。

### 13.5 新增 `service/tests/test_score_engine.py`

覆盖：

- 全量预测后按 pool 过滤。
- ranking universe 为必需列齐全的全量行。
- 空 pool 不调用模型。
- 不传 DB 时只返回结果。
- 传 DB 时写库。
- 返回统计和耗时。

### 13.6 更新 `service/tests/test_signal_ingest.py`

覆盖：

- 不再创建 score 子进程。
- `_score_ready()` 检查本地模型。
- 启动时创建 `ScoreEngine`。
- signature / pool 不变时跳过推理。
- board snapshots 先更新、score 后执行。
- 模型后台预加载成功 / 失败两种状态。
- 推理失败记录 last error / failed count，并按 interval 重试。
- live 与 replay 复用同一条 score 调用路径。
- 打分失败只记录 warning，不影响 quote / factor 链路。
- 暂停/恢复不再处理 score worker。

## 14. 验收标准

完成后：

1. 进程列表中不会再出现：

   ```text
   python -m app.score.worker
   ```

2. 代码中不再存在：

   ```text
   QSG_SCORE_PYZ
   limit_up.pyz
   model_cache_dir()
   ensure_extracted()
   ```

3. `service/app/score/worker.py` 被删除。

4. service 启动后，模型在 FastAPI 进程内后台预加载；加载失败只降级打分链路。
5. 每 `QSG_SCORE_INTERVAL` 秒最多执行一次模型推理。

6. 因子和 board pool 都没变时不重复推理。

7. `strategy_score` 仍能驱动看板显示 score / seal_prob。

8. board snapshots 先更新、score 后执行，score 不使用上一拍 pool。
9. live 与 replay 走同一条 `ScoreEngine` 路径。
10. 新读写均使用 `strategy_id='limit_up_v1'`，旧空 `strategy_id` 数据不迁移、不读取。
11. 后续新增算法时只需新增 `ScoringAlgorithm` 实现，不改 `SignalIngestManager`。

## 15. 风险与缓解

### 15.1 依赖进入 service 进程

以前 pyz 的 xgboost 依赖被隔离在 worker 进程；现在会进入 FastAPI service。

缓解：

- 启动后台预加载，加载失败只降级打分链路。
- 推理放 `asyncio.to_thread`。
- 控制调用频率。
- 后续如稳定性有问题，可以把模型线程池或 worker 模式做成可切换。

### 15.2 模型异常可能影响 service 内存 / CPU

缓解：

- `_run_score()` 捕获异常。
- interval 节流。
- signature / pool 去重。
- 记录 last error / failed count / last success。
- single-flight 防并发推理。
- 后续可加模型执行超时和退避。

### 15.3 截面排名必须全量预测

不能简单改成只算变化标的。

缓解：

- `ScoreEngine` 保持全量预测。
- 只在预测完成后按 pool 过滤。

### 15.4 共享内存重建时可能有旧因子

缓解：

- qsg-signal-live 重启时清空 `factor_store`。
- 重置 score signature。
- 等新因子写入后重新全量计算。

## 16. 实施顺序

1. 删除 `worker.py` 和旧 worker 测试。
2. 拆出 `types.py / features.py / algorithm.py / repository.py`。
3. 重写 `engine.py`，不再引用 worker。
4. 简化 `signal_ingest.py`，彻底移除 score 子进程逻辑。
5. 调整 `strategy_id` 和 `load_strategy_scores()`。
6. 更新配置和依赖。
7. 新增/更新测试。
8. 跑定向测试和模型加载 smoke test。

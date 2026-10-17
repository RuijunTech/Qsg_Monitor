# 打分运行时版本切换实现设计

**状态**：开发基线  
**适用范围**：因子 `.so`、Python `.pyz` 打分算法、独立 Runner、共享内存、运行时版本切换、候选验证、确认切换、回滚和任务追踪  
**状态来源**：SQLite 控制数据库  
**最后整理**：2026-10-18

本文是打分运行时版本切换的最终实现设计。实现时以本文为准。历史上将打分放在 FastAPI 进程内执行的 ADR 和设计文档已经废止，详见：

- `docs/adr/0003-limit-up-strategy-in-fastapi-process.md`
- `docs/design/score/in-memory-score-no-compat-plan.md`

## 1. 目标和边界

系统需要支持在程序运行期间替换因子和 Python 打分算法，同时保持主业务链路持续运行：

- 因子生产、行情处理和其他数据写入持续运行；
- 因子 `.so` 可以单独替换；
- Python 打分算法可以单独替换；
- 因子 `.so` 和 Python 算法可以同时替换；
- 新版本先隔离运行，验证通过后由用户确认切换；
- 切换过程中不停止 FastAPI 主服务；
- 正式版本出现问题时由用户手动发起回滚；
- 所有升级、验证、确认、回滚和重试过程都由 `task_id` 串联；
- 服务重启后可以依据 SQLite 恢复正式版本并处理未完成任务；
- 前端可以查看版本、进程、共享内存、任务步骤、验证指标和日志。

运行边界固定为：

```text
因子进程
    └── 加载因子 .so，生产因子值，写入因子共享内存

独立 Python Runner
    └── 读取指定因子共享内存，加载 .pyz，执行打分，写入分数共享内存

FastAPI
    └── 管理页面、任务、SQLite 状态、日志和正式分数消费

supervisor
    └── 启动、停止、监控因子进程、Python Runner 和共享内存
```

Python Runner 不加载因子 `.so`。FastAPI 不执行实时模型推理，也不直接导入候选算法。

## 2. 最终架构

### 2.1 进程关系

```text
FastAPI
  ├── 管理版本和任务
  ├── 读写 SQLite 控制数据库
  ├── 通过 127.0.0.1 HTTP 控制 supervisor
  └── 消费正式和候选分数共享内存

supervisor
  ├── 正式因子进程
  ├── 候选因子进程（因子发生变化时）
  ├── 正式 Python Runner
  ├── 候选 Python Runner
  └── 进程、共享内存和心跳管理
```

supervisor 由 FastAPI 拉起，但仍然是独立进程。生命周期规则如下：

- FastAPI 正常退出时，先清理候选链路，再停止正式链路和 supervisor；
- FastAPI 崩溃、被强制终止或其他异常退出时，也停止 supervisor 和受管 Runner；
- FastAPI 启动时无法恢复正式 release，FastAPI 启动失败；
- FastAPI 启动成功后，未确认候选任务不能自动晋级；
- supervisor 的控制接口只监听 `127.0.0.1`，并使用内部令牌。

### 2.2 候选链路

候选验证使用独立 Python 进程，不实现 `CandidateRunner`。

正式 Runner 继续作为基线运行，候选 Runner 读取指定共享内存并独立执行：

```text
只替换 Python：
正式因子共享内存 → 正式 Runner
正式因子共享内存 → 候选 Runner

只替换因子：
正式因子共享内存 → 正式 Runner
候选因子共享内存 → 候选 Runner

同时替换：
正式因子共享内存 → 正式 Runner
候选因子共享内存 → 候选 Runner
```

候选输出不得直接覆盖正式 `strategy_score`。

### 2.3 任务并发

同一时刻只允许一个升级、回滚或任务重试流程运行。

已有活动任务时，新请求直接返回任务冲突错误，建议使用 HTTP `409`。不允许通过新任务覆盖旧任务，也不允许多个候选同时等待确认。

## 3. 版本模型

### 3.1 因子 release

因子 release 是一套完整的因子 `.so` 集合，包含：

- 因子文件；
- 因子 manifest；
- 因子名称和顺序；
- ABI 和 schema 版本；
- 文件 SHA-256；
- 依赖信息。

因子进程根据 manifest 加载文件，不通过目录扫描或散落环境变量猜测版本。

### 3.2 Python score release

Python score release 是一个自包含 `.pyz` 及其运行元数据，包含：

- `.pyz` 文件；
- `.pyz` 的 SHA-256；
- 解压目录；
- 模型入口；
- 输入因子契约；
- 输出字段契约；
- 算法版本。

### 3.3 完整 release

完整 release 将一个因子 release 和一个 score release 绑定为可运行组合：

```json
{
  "release_id": "uuid",
  "factor_release_id": "uuid",
  "score_release_id": "uuid",
  "factor_schema_version": 4,
  "score_input_schema_version": 4,
  "score_output_schema_version": 1,
  "created_by": "operator-id",
  "created_at": "2026-10-18T10:00:00+08:00"
}
```

系统真正切换和回滚的是完整 `release`，不分别维护两个 active 指针。这样可以避免因子版本和 Python 算法版本不匹配。

`release_id` 使用 UUID。release 创建后不可覆盖，历史 release 永久保留。

### 3.4 运行状态

运行状态保存在 SQLite，不使用 `active.json`：

```json
{
  "desired_release_id": "uuid",
  "actual_release_id": "uuid",
  "candidate_release_id": "uuid",
  "previous_release_id": "uuid",
  "active_task_id": "uuid",
  "active_score_segment": "segment-id",
  "candidate_score_segment": "segment-id",
  "activation_seq": 18,
  "generation": 7,
  "state": "RUNNING"
}
```

字段含义：

- `desired_release_id`：当前任务希望最终生效的 release；
- `actual_release_id`：当前实际运行并允许写正式结果的 release；
- `candidate_release_id`：正在验证的 release；
- `previous_release_id`：最近一次正式切换前的 release；
- `active_task_id`：当前活动任务；
- `active_score_segment`：正式分数段；
- `candidate_score_segment`：候选分数段；
- `activation_seq`：正式输出切换边界；
- `generation`：每次正式切换递增；
- `state`：当前运行状态。

## 4. 文件目录和上传规则

建议目录：

```text
runtime/
├── staging/
│   └── <upload_session_id>/
│       ├── factor/
│       ├── score/
│       └── upload-manifest.json
├── releases/
│   ├── factor/
│   │   └── <factor_release_id>/
│   ├── score/
│   │   └── <score_release_id>/
│   └── combined/
│       └── <release_id>/
│           └── release.json
├── artifacts/
│   └── sha256-<hash>/
└── expanded/
    └── sha256-<hash>/
```

物理文件按 SHA-256 去重。上传暂存目录和失败任务文件永久保留，用于审计和问题复现。

### 4.1 `.so` 上传

用户一次上传一个 `.so` 文件。文件名允许任意格式，但后端通过服务端维护的文件名映射表识别对应的规范 `factor_name`：

```text
上传文件名 → canonical factor_name
```

未知文件名拒绝上传。映射表必须记录：

```text
filename
factor_name
architecture
abi_version
enabled
```

同一上传暂存区允许重新上传同名文件，新的上传覆盖暂存文件。已经生成的 factor release 目录永远不可覆盖。

用户点击“确定升级”后，后端以当前正式因子 release 为基础：

1. 复制当前因子 manifest；
2. 根据文件名映射定位被替换因子；
3. 替换该因子文件；
4. 校验 `.so`；
5. 生成新的不可变 factor release；
6. 记录完整哈希和任务来源。

### 4.2 `.pyz` 上传和加载

Python 算法只接受自包含 `.pyz`。上传阶段必须完成：

- 文件完整性校验；
- SHA-256 校验；
- `limit_up` 入口校验；
- `load_model("model")` 校验；
- `model.predict()` 校验；
- 模型文件校验；
- 输入输出契约校验。

supervisor 根据 release 配置找到 `.pyz`，校验后解压到：

```text
expanded/sha256-<hash>/
```

正式 Runner 通过可复用 Python 库接口调用：

```python
model = limit_up.load_model("model")
result = model.predict(factors_df, skip_invalid=True)
```

第一阶段实时协议使用原始因子输入和 `predict()`，暂不使用 `predict_features()`。

原有命令行接口继续保留，用于回放、静态校验和人工测试：

```text
python limit_up.pyz --input factors.csv --output preds.csv --skip-invalid
```

## 5. 数据契约

### 5.1 因子输入契约

契约必须记录：

```text
factor_name
factor_count
factor_order
field_name
field_type
factor_schema_version
missing_factor_policy
```

Runner 按因子名称匹配，再按照契约顺序组装 DataFrame。

缺失因子统一填 `0`，同时记录：

```text
missing_stock_count
missing_factor_count
missing_ratio
```

缺失股票比例超过默认阈值时，候选验证失败。

### 5.2 因子共享内存读取

当前因子共享内存是覆盖式槽位表，没有全局快照号。读取流程固定为：

1. 读取槽位签名；
2. 读取当前所有因子；
3. 再次读取槽位签名；
4. 签名变化时重试一次；
5. 仍不一致时记录无效快照。

候选 Python Runner 必须读取绑定共享内存中的最新数据，不能读取 FastAPI 内部旧的 `factor_store` 缓存。

### 5.3 Runner 配置

supervisor 生成不可变 `runner-config.json`，Runner 只通过 `--config` 接收配置：

```json
{
  "task_id": "uuid",
  "release_id": "uuid",
  "role": "formal",
  "algorithm_path": "runtime/releases/score/uuid/limit_up.pyz",
  "expanded_path": "runtime/expanded/sha256-xxxx",
  "factor_shared_memory": "factor-shm-name",
  "score_shared_memory": "score-shm-name",
  "score_segment_id": "segment-id",
  "input_schema_version": 4,
  "output_schema_version": 1,
  "log_path": "runtime/logs/uuid.log",
  "heartbeat_interval_seconds": 1
}
```

共享内存地址、任务、release、算法路径和输出段必须明确传给 Runner。

### 5.4 分数输出契约

分数共享内存使用追加序列帧，每帧至少包含：

```text
seq
release_id
task_id
strategy_id
trade_date
ts_code
score
seal_prob
input_ts
produced_at
```

结果业务 key 固定为：

```text
(trade_date, ts_code)
```

同一个 key 保留最新结果。

候选结果只写入候选分数段和 FastAPI 内存验证区，不写正式 `strategy_score`。

Runner 每 5 秒全量重发内存中的最新结果。分数共享内存达到 80% 容量时创建新段并切换。

消费者重启后从当前段尾部继续读取。发现序列缺口时：

1. 记录告警；
2. 等待 Runner 全量重发；
3. 用最新结果补齐内存状态。

`strategy_score` 增加：

```text
release_id
task_id
activation_seq
```

消费者拒绝写入不等于当前 `actual_release_id` 的正式结果。

## 6. 任务生命周期

### 6.1 前端创建任务

前端流程：

```text
打开版本管理页面
    ↓
查看 actual release、desired release、candidate release
    ↓
可选上传 .so
    ↓
可选上传 .pyz
    ↓
查看上传哈希和静态检查
    ↓
选择只换因子、只换 Python 或同时替换
    ↓
点击“确定升级”
```

上传阶段只创建 `upload_session_id`。点击“确定升级”时才创建 `task_id`。

后端在一个 SQLite 事务中：

1. 读取当前 `actual_release_id`；
2. 生成 UUID 类型 `task_id`；
3. 保存任务基线 release；
4. 保存上传内容和用户选择；
5. 生成工作步骤；
6. 设置任务状态为 `CREATED`；
7. 提交事务；
8. 异步执行任务。

创建新任务时，基线必须取当前实际运行的 `actual_release_id`，不能使用上一次失败任务的目标版本。

### 6.2 任务状态

任务状态固定为：

```text
CREATED
PREPARING
VALIDATING
RUNNING_CANDIDATE
VERIFYING
READY_TO_SWITCH
SWITCHING
SUCCEEDED
FAILED
CANCELLED
INTERRUPTED
ROLLED_BACK
```

步骤状态固定为：

```text
PENDING
RUNNING
SUCCEEDED
SKIPPED
FAILED
```

### 6.3 任务步骤

完整流程步骤：

```text
prepare_upload
validate_factor
validate_score
build_release
start_candidate_factor
start_candidate_score
warmup_candidate
verify_candidate
finish_observation
wait_confirmation
activate_release
cleanup_old_runtime
```

只替换 Python 时：

```text
prepare_upload           RUNNING
validate_factor          SKIPPED
validate_score           PENDING
build_release            PENDING
start_candidate_factor   SKIPPED
start_candidate_score    PENDING
warmup_candidate         PENDING
verify_candidate         PENDING
finish_observation       PENDING
wait_confirmation        PENDING
activate_release         PENDING
cleanup_old_runtime      PENDING
```

只替换因子时，`validate_score` 和 `start_candidate_score` 根据是否需要候选算法重启生成；未变化组件的步骤标记为 `SKIPPED`。

同时替换时，先分别校验因子和 Python，再生成完整候选 release，最后启动候选因子链路和候选 Python Runner。

### 6.4 重试

同一个任务重试不创建新 `task_id`，而是增加 `attempt_no`。

最多自动重试 3 次，退避间隔为：

```text
1 秒、5 秒、15 秒
```

只重试临时故障：

- 进程启动失败；
- 共享内存暂不可用；
- 短暂 I/O 错误；
- 短暂连接失败。

契约、哈希、ABI、入口和 schema 错误直接失败。

重试前清理上一次候选进程和候选共享内存，复用已经生成的不可变 release。

### 6.5 任务失败和取消

任务失败、取消或超时后：

```text
candidate_release_id = NULL
desired_release_id = actual_release_id
```

同时清理：

- 候选因子进程；
- 候选 Python Runner；
- 候选共享内存；
- 候选分数段；
- 候选临时运行配置。

失败任务保留上传文件、release 文件、步骤记录和日志。

## 7. 候选验证

### 7.1 静态验证

因子 `.so` 验证：

- 文件存在；
- 文件哈希正确；
- 文件名映射有效；
- ABI 兼容；
- 因子名称唯一；
- manifest 和实际文件一致；
- 输出字段符合契约；
- schema 版本正确；
- 依赖字段存在。

Python `.pyz` 验证：

- 文件哈希正确；
- `limit_up.load_model()` 可调用；
- `model.predict()` 可调用；
- 模型文件存在；
- 依赖可以加载；
- 输入因子契约匹配；
- 输出字段、类型和值域正确。

静态验证失败时：

```text
task.status = FAILED
actual_release_id 保持不变
candidate_release_id = NULL
候选进程不启动或立即清理
```

### 7.2 候选运行检查

候选链路启动后检查：

- 因子进程是否存活；
- Python Runner 是否存活；
- 心跳是否持续；
- 因子共享内存是否持续更新；
- 输入数据是否新鲜；
- 输出数据是否新鲜；
- 缺失因子比例；
- 无效输出比例；
- 推理延迟；
- CPU；
- 内存；
- 输出数量；
- score 整体统计；
- `seal_prob` 整体统计。

### 7.3 首版默认阈值

默认阈值先固定在代码常量中：

```text
heartbeat <= 5 秒
input freshness <= 10 秒
output freshness <= 10 秒
missing stock ratio <= 5%
invalid output ratio <= 1%
p95 inference latency <= 2 秒
CPU <= 80%
memory <= 80%
```

整体统计不做逐股票、逐日期逐条比较，比较以下摘要：

```text
输出数量
score 均值
score 标准差
score 分位数
seal_prob 汇总
```

默认通过标准：

```text
输出数量相对偏差 <= 10%
均值相对偏差 <= 20%
标准差相对偏差 <= 20%
分位数相对偏差 <= 20%
seal_prob 汇总相对偏差 <= 20%
```

近零值使用固定绝对误差。

### 7.4 观察和结束

候选启动后进入 `VERIFYING`。用户通过页面手动点击“结束观察”。

候选出现严重异常或任何指标超过阈值时立即失败，不重置观察窗口。

用户点击结束观察时，只有全部默认阈值通过，任务才进入：

```text
READY_TO_SWITCH
```

候选验证最长 30 分钟。候选进入 `READY_TO_SWITCH` 后，用户 30 分钟内没有确认，任务自动失败并清理候选资源。

## 8. 确认切换

确认接口：

```text
POST /admin/scoring/tasks/{task_id}/confirm
```

确认前检查：

- 当前 `actual_release_id` 仍等于任务基线；
- 没有其他活动任务；
- 候选进程健康；
- 候选共享内存仍在更新；
- 候选 release 文件和哈希仍有效；
- 所有验证阈值通过；
- `generation` 没有发生冲突。

确认切换在 SQLite 事务中完成：

```text
actual_release_id = candidate_release_id
previous_release_id = old_actual_release_id
desired_release_id = candidate_release_id
candidate_release_id = NULL
active_score_segment = candidate_score_segment
candidate_score_segment = NULL
activation_seq = activation_seq + 1
generation = generation + 1
```

候选因子进程和候选 Python Runner 直接提升为正式进程，不重新启动。

正式消费者按新的 `activation_seq` 接受候选分数段。旧正式进程停止，旧共享内存和旧输出段删除，旧 release 文件永久保留。

## 9. 正式运行异常和回滚

### 9.1 正式运行异常

正式运行异常时：

- 不自动回滚；
- 页面显示告警；
- 记录结构化日志和验证指标；
- 因子进程或 Python Runner 崩溃后，按 `1、5、15 秒`最多重启三次；
- 三次仍失败后保持故障状态，等待用户操作。

技术故障和业务结果异常都由用户手动发起回滚。

### 9.2 回滚任务

回滚创建新的任务：

```json
{
  "operation": "rollback",
  "parent_task_id": "uuid",
  "target_release_id": "uuid"
}
```

回滚页面默认选择 `previous_release_id`，同时允许选择其他已验证且文件完整的历史 release。

回滚直接复用原不可变 release，不重新复制生成 release。

回滚流程：

1. 创建回滚 `task_id`；
2. 启动目标 release 的因子进程；
3. 启动目标 release 的 Python Runner；
4. 创建目标共享内存；
5. 执行完整健康和输出验证；
6. 用户确认；
7. 按 `activation_seq` 原子切换；
8. 停止当前正式链路；
9. 更新 `actual_release_id`；
10. 保留原升级任务的历史状态和日志。

回滚目标启动失败或验证失败时，保持当前正式版本，回滚任务进入 `FAILED`，不强制切换。

回滚窗口默认 30 分钟，可配置。历史 release 文件永久保留。

## 10. SQLite 数据模型

使用独立的 SQLite 控制数据库。建议启用 WAL，所有状态变更使用事务。

### 10.1 `upload_sessions`

```text
upload_session_id
operator_id
factor_file_path
score_file_path
factor_sha256
score_sha256
status
created_at
updated_at
```

### 10.2 `releases`

```text
release_id
factor_release_id
score_release_id
factor_schema_version
score_input_schema_version
score_output_schema_version
manifest_path
status
created_by
created_at
```

### 10.3 `workflow_tasks`

```text
task_id
operation
base_release_id
target_release_id
status
current_step
parent_task_id
created_by
created_at
updated_at
```

### 10.4 `workflow_steps`

```text
step_id
task_id
step_name
step_order
status
attempt_count
retryable
last_error
started_at
finished_at
```

### 10.5 `workflow_step_attempts`

```text
attempt_id
step_id
attempt_no
status
result_json
error
started_at
finished_at
```

### 10.6 `task_logs`

```text
log_id
task_id
step_id
level
event_type
message
details_json
created_at
```

`workflow_steps` 保存步骤当前状态，`workflow_step_attempts` 保存每次执行结果，`task_logs` 保存过程事件，三者不重复。

### 10.7 `validation_results`

```text
validation_id
task_id
release_id
metric_name
actual_value
threshold_value
status
observed_at
```

### 10.8 `runtime_state`

```text
singleton_id
desired_release_id
actual_release_id
candidate_release_id
previous_release_id
active_task_id
active_score_segment
candidate_score_segment
activation_seq
generation
state
updated_at
```

### 10.9 `runtime_instances`

```text
runtime_id
task_id
release_id
role
process_type
pid
factor_shared_memory
score_shared_memory
score_segment_id
status
last_heartbeat_at
started_at
stopped_at
```

### 10.10 `score_segments`

```text
segment_id
task_id
release_id
role
shared_memory_name
start_seq
end_seq
capacity
status
created_at
closed_at
```

### 10.11 `score_consumer_state`

```text
consumer_name
segment_id
last_seq
last_activation_seq
updated_at
```

### 10.12 `factor_file_aliases`

```text
filename
factor_name
architecture
abi_version
enabled
updated_at
```

## 11. API 和前端页面

### 11.1 管理接口

```text
POST /admin/scoring/uploads
POST /admin/scoring/tasks
GET  /admin/scoring/runtime
GET  /admin/scoring/tasks/{task_id}
GET  /admin/scoring/tasks/{task_id}/logs
POST /admin/scoring/tasks/{task_id}/finish-observation
POST /admin/scoring/tasks/{task_id}/confirm
POST /admin/scoring/tasks/{task_id}/cancel
POST /admin/scoring/tasks/{task_id}/retry
POST /admin/scoring/rollback
```

所有变更接口要求管理员权限，并记录：

```text
operator_id
task_id
operation
request_time
result
```

同一命令重复提交时，后端按照当前任务状态幂等处理，不重复启动进程、不重复切换 release。

### 11.2 版本管理页面

页面支持：

- 查看正式 release；
- 查看实际运行 release；
- 查看期望 release；
- 查看候选 release；
- 查看上一 release；
- 上传 `.so`；
- 上传 `.pyz`；
- 选择替换因子、替换 Python 或同时替换；
- 查看文件哈希和静态校验；
- 查看任务步骤；
- 查看因子进程和 Python Runner 状态；
- 查看共享内存和输出新鲜度；
- 手动结束观察；
- 确认切换；
- 取消任务；
- 重试任务；
- 选择历史 release 回滚；
- 查看验证指标和任务日志。

前端每 1～2 秒轮询数据库驱动的任务接口和运行状态接口。任务进入 `SUCCEEDED`、`FAILED`、`CANCELLED`、`INTERRUPTED` 或 `ROLLED_BACK` 后停止轮询。

前端不直接访问 `.so`、`.pyz`、进程或共享内存。

## 12. 启动、停止和恢复

### 12.1 首次部署

部署初始化命令必须显式注册初始 release：

1. 校验初始因子文件和 `.pyz`；
2. 生成初始 manifest；
3. 写入 `releases`；
4. 写入 `runtime_state.actual_release_id`；
5. 写入 `runtime_state.desired_release_id`；
6. 初始化 `generation` 和 `activation_seq`；
7. 启动正式链路。

不允许启动时扫描目录猜测正式版本。

### 12.2 FastAPI 启动

启动顺序：

1. 运行数据库迁移；
2. 读取 `runtime_state`；
3. 校验 actual release 文件和哈希；
4. 启动 supervisor；
5. 按 actual release 启动正式因子进程和正式 Python Runner；
6. 核对进程、共享内存和数据库版本；
7. 将未确认候选任务标记为 `INTERRUPTED`；
8. 对外提供管理 API。

恢复失败时 FastAPI 启动失败。

### 12.3 状态不一致

如果 SQLite 中的 `actual_release_id` 与现场进程或共享内存中的 release 不一致：

1. 停止受管进程；
2. 清理不匹配共享内存；
3. 按 SQLite 的 actual release 重建正式链路；
4. 写入恢复日志。

SQLite 是控制状态唯一权威来源，现场进程不能反向覆盖正式版本。

### 12.4 切换中断

如果系统在 `SWITCHING` 阶段崩溃：

1. 使用 `activation_seq`；
2. 检查进程握手；
3. 检查分数共享内存元数据；
4. 能明确确认切换完成时恢复新版本；
5. 无法确认时恢复旧正式版本；
6. 任务标记为 `INTERRUPTED`；
7. 不自动确认候选版本。

## 13. 现有代码边界调整

本文只定义实现方向，当前阶段不修改代码。开始开发后需要调整：

- `service/app/quote/signal_ingest.py`：移除 FastAPI 进程内 `ScoreEngine` 的实时生命周期；
- `service/app/score/algorithm.py`：改为 Runner 可复用的算法调用边界；
- `service/app/score/worker.py`：按新的独立 Runner 协议重构或替换；
- 因子进程：按 factor manifest 加载 `.so`；
- `strategy_score`：增加 release、task 和 activation 元数据；
- 分数消费者：增加分段、序列、重发和消费状态；
- supervisor：增加进程、共享内存、候选和正式版本管理；
- FastAPI：增加版本、任务、验证、确认和回滚 API；
- frontend：增加版本管理页面和任务轮询；
- 部署配置：增加控制数据库、runtime 目录、supervisor 和 Runner 配置；
- 旧的进程内打分 ADR 和设计文档：保留为历史记录并标记废止。

## 14. 实施阶段

### 阶段一：契约和数据库

- 固化 release manifest；
- 固化 factor 和 score 输入输出契约；
- 建立 SQLite 表和迁移；
- 实现 task、step、attempt、log 和 runtime 状态机；
- 实现任务幂等和单任务锁。

### 阶段二：文件和版本管理

- 实现上传暂存；
- 实现文件名映射；
- 实现 SHA-256；
- 实现 `.so` 静态校验；
- 实现 `.pyz` 校验和 `expanded/<sha256>/` 解压；
- 实现不可变 release。

### 阶段三：supervisor 和 Runner

- 实现 supervisor 控制接口；
- 实现因子进程按 manifest 加载；
- 实现独立 Python Runner；
- 实现 `runner-config.json`；
- 实现正式和候选进程；
- 实现启动、停止、心跳和有限重启。

### 阶段四：共享内存和正式输出

- 实现最新因子快照读取；
- 实现槽位签名检查；
- 实现分数追加帧；
- 实现候选分数段；
- 实现 5 秒全量重发；
- 实现 80% 容量段切换；
- 实现消费者断点恢复；
- 实现 `activation_seq` 原子切换；
- 实现 `strategy_score` release 校验。

### 阶段五：任务 API 和前端

- 实现上传接口；
- 实现任务创建；
- 实现步骤和日志接口；
- 实现观察结束；
- 实现确认、取消、重试和回滚；
- 实现版本管理页面；
- 实现 1～2 秒轮询；
- 实现管理员权限和操作审计。

### 阶段六：迁移和上线

- 新旧链路分阶段对照运行；
- 用配置切换正式输出；
- 验证独立 Runner 的生产结果；
- 停用 FastAPI 进程内实时打分；
- 更新部署文档；
- 废止旧实现文档。

## 15. 测试和验收

自动化测试必须同时使用：

- 可控测试 `.so`；
- 可控测试 `.pyz`；
- 一次真实 `limit_up.pyz` 集成测试。

必须测试：

- 只替换 `.so`；
- 只替换 Python；
- 同时替换；
- 不上传其中一个组件；
- 暂存区同名文件重新上传；
- 文件名映射失败；
- 哈希错误；
- ABI 不兼容；
- `.pyz` 入口错误；
- 因子缺失并填 `0`；
- 缺失比例超阈值；
- Python Runner 崩溃；
- 因子进程崩溃；
- 进程有限重启；
- 共享内存停止更新；
- 共享内存槽位变化；
- 分数序列缺口；
- 分数全量重发；
- 分数段达到 80%；
- CPU、内存和延迟超阈值；
- 整体统计超阈值；
- 候选验证失败；
- 手动结束观察；
- 观察超时；
- 30 分钟未确认；
- 重复确认、取消、重试和回滚；
- 切换中断；
- FastAPI 正常退出；
- FastAPI 异常退出；
- SQLite 与现场进程版本不一致；
- FastAPI 重启恢复；
- 回滚成功；
- 回滚目标验证失败；
- 完整升级、确认、运行和回滚链路。

验收标准：

1. 主服务可以持续运行并完成运行时版本切换；
2. 因子生产和数据写入不因候选验证停止；
3. Python Runner 通过共享内存读取最新因子数据；
4. Python Runner 不加载因子 `.so`；
5. 候选结果不会写入正式结果；
6. 所有步骤、日志、进程和共享内存都能通过 `task_id` 追踪；
7. 重复管理请求不会重复切换；
8. 失败、取消、重试和重启后状态可以收敛；
9. 历史 release 可以完整验证后回滚；
10. 真实 `limit_up.pyz` 可以通过正式实时协议运行。

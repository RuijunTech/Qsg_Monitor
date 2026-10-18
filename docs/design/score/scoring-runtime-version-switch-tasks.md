# 打分运行时版本切换 · 实施任务清单

**状态**：待执行  
**来源设计**：[`scoring-runtime-version-switch-design.md`](scoring-runtime-version-switch-design.md)（决策 D1~D12 见该文 §0）  
**拆分依据**：设计文 §14 阶段一~六  
**最后整理**：2026-10-18

## 0. 使用约定

- 任务 ID 稳定，格式 `P<阶段号>-<两位序号>`；GitHub issue 标题建议 `[RVS][P1-01] <任务名>`，标签 `scoring-runtime` + 角色标签（`python-svc` / `rust-agg` / `frontend`）。
- 每个任务的“验收”必须可自动化或可人工复现，默认都要落到 `service/tests/` 或 `frontend` 的构建/类型检查。
- “依赖”只列硬依赖；未列出的任务默认可并行。
- 规模：S ≤ 0.5 天、M ≈ 1~2 天、L ≈ 3~5 天（单人）。
- 跨仓库任务在任务名后标 `[rust]`，仓库为 `qsg-aggregation`（必要时联动 `hlib_rs`）。

## 1. 代码落位（新模块地图）

```text
service/app/scoring/               控制面领域逻辑（跑在 FastAPI 进程内）
  control_db.py                    控制库连接、DDL、迁移、事务封装
  contracts.py                     因子输入/分数输出契约常量（Runner 与 FastAPI 共用）
  schemas.py                       pydantic 请求/响应 + 行模型
  uploads.py                       上传暂存、文件级检查、SHA-256
  aliases.py                       factor 文件名 → canonical name 映射
  releases.py                      manifest 校验、release 构建、不可变目录
  workflow.py                      状态机、步骤、attempt、重试、task_logs
  runtime_state.py                 单例状态读写、激活事务
  validator.py                     校验子进程编排（.so / .pyz）
  supervisor_client.py             supervisor 控制客户端（127.0.0.1 + token）
  score_consumer.py                分数段消费 → strategy_score
  verification.py                  候选指标聚合、阈值判定（含盘后推进性）
  router_admin.py                  /admin/scoring/*
  init_release.py                  部署初始化命令（python -m app.scoring.init_release）

service/app/supervisor/            独立进程（FastAPI 拉起）
  __main__.py                      入口、token、ppid 看护
  control_server.py                本地控制 API（start/stop/status/heartbeat/segment）
  segment_manager.py               因子段/分数段的创建与删除
  process_manager.py               因子进程与 Runner 的启动、重启预算、stderr 尾

service/app/runner/                独立 Runner 进程（正式 / 候选同构）
  __main__.py                      入口 --config
  config.py                        runner-config.json 解析与校验
  factor_snapshot.py               ver 向量快照 + 缺失填 0 + 契约顺序组装
  model_runtime.py                 pyz 加载、predict、延迟/无效行统计、--validate-only
  score_writer.py                  分数帧追加、5 秒全量重发、80% 申请切段
  control_link.py                  心跳、角色状态、切段请求

service/tests/fixtures/scoring/    可控测试 .so / .pyz 构造脚本与夹具
frontend/app/admin/scoring/page.tsx
frontend/components/scoring/*.tsx
frontend/lib/scoringApi.ts
frontend/lib/useScoringTasks.ts
```

## 2. 阶段总览

| 阶段 | 任务 | 退出条件（门禁） |
| --- | --- | --- |
| 一 · 契约和数据库 | P1-01 ~ P1-08 | 12 张表可迁移；状态机与重试单测通过；能创建一个 `CREATED` 任务并在 SQLite 里看到完整步骤 |
| 二 · 文件和版本管理 | P2-01 ~ P2-08 | 能上传 `.so`/`.pyz`、生成不可变 combined release、`/admin/scoring/tasks` 返回 `task_id` 并 409 防并发 |
| 三 · supervisor 和 Runner | P3-01 ~ P3-10 | 正式链路可由 supervisor 拉起；Runner 能读因子段、加载 pyz、写分数段；候选链路可独立起停 |
| 四 · 共享内存和正式输出 | P4-01 ~ P4-07 | FastAPI 从分数段消费并写 `strategy_score`；候选结果不进正式库；切换后消费者按新段工作 |
| 五 · 任务 API 和前端 | P5-01 ~ P5-08 | 页面可完成“上传 → 建任务 → 观察 → 确认 → 回滚”全流程，终态停止轮询 |
| 六 · 迁移和上线 | P6-01 ~ P6-05 | 新旧链路双跑一致；灰度开关可回退；旧进程内打分下线；演练记录归档 |

建议节奏：阶段一与 P2-01、P3-01、P5-04 并行启动；阶段三、四可两人并行（进程面 / 数据面）；阶段五在 P4-01 完成即可介入。

---

## 3. 阶段一 · 契约和数据库

| ID | 任务 | 依赖 | 涉及文件 | 验收 |
| --- | --- | --- | --- | --- |
| P1-01 | 控制库 DDL 与迁移：12 张表按设计 §10 建表，WAL + `busy_timeout`，`runtime_state` 单例行幂等插入 | — | `scoring/control_db.py`、`scoring/migrations/001_init.sql`、`tests/test_scoring_control_db.py` | 空库初始化后 12 表存在、单例行存在；重复执行无副作用；并发读写不报 locked |
| P1-02 | release manifest 契约：factor / score / combined 三类 JSON 结构与校验器（含 UUID、哈希格式、schema 版本、因子顺序唯一性） | — | `scoring/releases.py`（先只放 schema+校验）、`tests/test_scoring_manifest.py` | 合法样例通过、缺字段/重复因子/坏哈希被拒；校验错误信息含字段路径 |
| P1-03 | 输入输出契约常量：因子输入契约（name/count/order/type/schema=4/missing 策略）与分数输出契约（帧字段、业务 key、schema=1）集中定义，杜绝散落字符串 | — | `scoring/contracts.py`、`tests/test_scoring_contracts.py` | 契约对象可序列化为 JSON 并回读一致；Runner 与 FastAPI 引用同一常量 |
| P1-04 | 任务状态机：`workflow_tasks` 状态集合、合法迁移表、命令幂等（重复 confirm/cancel/retry 不重复副作用）、单活动任务锁 | P1-01 | `scoring/workflow.py`、`tests/test_scoring_state_machine.py` | 非法迁移抛 typed error；两个并发建任务只成功一个；重复命令返回既有结果 |
| P1-05 | 步骤执行器：`workflow_steps` / `workflow_step_attempts` / `task_logs` 三层落库，重试预算 1/5/15 秒、可重试错误分类、`SKIPPED` 语义 | P1-04 | `scoring/workflow.py`、`tests/test_scoring_steps.py` | 临时故障重试 3 次后 FAILED；契约类错误不重试；attempt 逐次留痕；步骤顺序与 §6.3 一致 |
| P1-06 | `runtime_state` 访问层：读写、`activation_seq`/`generation` 自增、激活事务（含因子/分数段指针翻转，设计 §8 的 10 条赋值） | P1-01 | `scoring/runtime_state.py`、`tests/test_scoring_runtime_state.py` | 事务失败整体回滚；自增单调；单例约束生效 |
| P1-07 | 审计与日志查询：操作审计（operator/task/operation/result）与 `task_logs` 分页查询，日志级别与 `event_type` 枚举 | P1-01、P1-05 | `scoring/schemas.py`、`scoring/workflow.py`、`tests/test_scoring_logs.py` | 每次变更接口调用必有一条审计；分页排序稳定；无 task 时返回空页 |
| P1-08 | 部署初始化命令：注册初始 release、8 条 `factor_file_aliases`、`runtime_state`（含 `active_factor_segment`） | P1-01~P1-03、P2-04、P2-05 | `scoring/init_release.py`、`scripts/`、`tests/test_scoring_init.py` | 空环境一次执行后可直接启动；重复执行幂等；缺文件/哈希不符时非零退出且不写状态 |

## 4. 阶段二 · 文件和版本管理

| ID | 任务 | 依赖 | 涉及文件 | 验收 |
| --- | --- | --- | --- | --- |
| P2-01 | 测试夹具：可控因子 `.so`（固定输出）与可控 `.pyz`（固定 `predict` 输出、缺列/超时/崩溃开关）构造脚本 | — | `tests/fixtures/scoring/`、`tests/test_scoring_fixtures.py` | 夹具可重复构建；`.pyz` 通过 `--validate-only`；可模拟“入口错误/哈希不符/输出为空”三种失败 |
| P2-02 | 上传暂存：`POST /admin/scoring/uploads`，流式落盘到 `runtime/staging/<upload_session_id>/`，大小上限、zip 结构、SHA-256、`upload_sessions` 落库 | P1-01、P1-03 | `scoring/uploads.py`、`scoring/router_admin.py`、`tests/test_scoring_uploads.py` | 超过上限 413；非 zip 400；同名重复上传覆盖暂存且哈希更新；返回体含会话 ID 与哈希 |
| P2-03 | 文件名映射：`factor_file_aliases` 读写 + 上传文件名识别（未知拒绝），架构/ABI/启用位校验 | P1-01、P1-02 | `scoring/aliases.py`、`tests/test_scoring_aliases.py` | 未登记文件名 400 且不落盘；禁用别名拒绝；映射大小写/后缀处理有明确规则并单测覆盖 |
| P2-04 | `.so` 静态校验：[rust] 校验 bin（或 supervisor 一次性子进程）检查哈希、ABI、导出因子名、manifest 一致性 | P2-01、P2-03 | `scoring/validator.py`、qsg-aggregation 校验 bin、`tests/test_scoring_so_validation.py` | 良性 `.so` 通过；坏 ABI/缺导出/名称冲突被拒；校验在子进程执行（父进程无 `dlopen`） |
| P2-05 | `.pyz` 校验与解压：supervisor 以 `--validate-only` 执行入口/`load_model`/`predict`/契约校验，通过后原子解压到 `runtime/expanded/sha256-<hash>/` | P2-01、P3-01 | `scoring/validator.py`、`runner/model_runtime.py`、`tests/test_scoring_pyz_validation.py` | 缺 `model/`、坏入口、`predict` 抛错均失败；解压幂等（同哈希不重复）；失败不留半成品目录 |
| P2-06 | 不可变 release 构建：factor release（复制当前 manifest + 替换单因子）、combined release（绑定两端 + `release.json`），禁止覆盖 | P1-02、P2-04、P2-05 | `scoring/releases.py`、`tests/test_scoring_release_build.py` | 构建后目录只读；重复构建同输入产生不同 UUID 但不改旧目录；缺文件/哈希不符拒绝 |
| P2-07 | 磁盘布局与保留策略：`runtime/` 目录常量、权限、失败任务与暂存件永久保留、`expanded` 与 `artifacts` 去重、日志路径约定 | P1-01 | `scoring/control_db.py`（路径配置）、`docs/operations_manual.md` 增补 | 首次运行自动建目录；无权限时启动期明确报错；同哈希只存一份 |
| P2-08 | 任务创建接口：`POST /admin/scoring/tasks` 单事务内取基线、生成 `task_id`、保存上传与选择、生成步骤、`CREATED`，异步派发；活动任务 409 | P1-04、P1-05、P2-06 | `scoring/router_admin.py`、`scoring/workflow.py`、`tests/test_scoring_task_create.py` | 基线取 `actual_release_id`（非上次失败目标）；组件未变时步骤为 `SKIPPED`；并发只成功一个；异步派发可观测 |

## 5. 阶段三 · supervisor 和 Runner

| ID | 任务 | 依赖 | 涉及文件 | 验收 |
| --- | --- | --- | --- | --- |
| P3-01 | supervisor 骨架：独立进程、`127.0.0.1` + 内部 token、`start/stop/status/heartbeat` 控制接口、ppid 看护（父进程消失自行退出） | P1-01 | `supervisor/__main__.py`、`supervisor/control_server.py`、`tests/test_scoring_supervisor.py` | 无 token 401；FastAPI 进程被 kill 后 supervisor 在 5s 内退出；状态接口返回受管进程清单 |
| P3-02 | 段管理：按 §2.4 命名创建/删除因子段与分数段、启动前清 flink+shm、`score_segments` 落库、`runtime_instances` 记录 | P3-01 | `supervisor/segment_manager.py`、`tests/test_scoring_segments.py` | 同角色+任务段名稳定；候选段不覆盖正式段；删除后 `/dev/shm` 与 flink 均不存在；残留段被清理 |
| P3-03 | 因子进程管理：按启动命令拉起、stderr 尾、退出分类、1/5/15 秒最多 3 次重启、收盘退出语义（`--no-close-check` 兼容） | P3-01、P3-02 | `supervisor/process_manager.py`、`tests/test_scoring_factor_process.py` | 模拟崩溃触发有限重启；预算耗尽后保持故障并上报；正常收盘不重启 |
| P3-04 | [rust] factor manifest 加载：`qsg-aggregation` 的因子宿主支持 `--manifest <json>`（因子名/顺序/路径/ABI），保留 `--signals` 兼容 | — | qsg-aggregation `crates/factor-live/src/main.rs` 等 | manifest 顺序即加载顺序；缺文件/ABI 不符启动失败并输出明确错误；旧参数仍可用 |
| P3-05 | Runner 骨架：`python -m app.runner --config`、配置校验（必填段名/release/schema）、心跳与角色状态上报、`--validate-only` 模式 | P3-01 | `runner/__main__.py`、`runner/config.py`、`runner/control_link.py`、`tests/test_scoring_runner.py` | 缺字段拒绝启动；心跳按 1s 上报；`--validate-only` 校验后退出 0/非 0 |
| P3-06 | Runner 因子读取：全表 `ver` 向量快照（§5.2）、逐槽 seqlock、缺失填 0、按契约顺序组装 DataFrame、缺失统计 | P3-05、P2-01 | `runner/factor_snapshot.py`、`tests/test_scoring_factor_snapshot.py` | 读窗口内有写入时重试一次；仍冲突记无效快照且不出分；缺失因子填 0 且 `missing_ratio` 正确 |
| P3-07 | Runner 模型运行时：解压目录加载 pyz、`load_model`/`predict(skip_invalid=True)`、无效行/延迟统计、异常隔离（单轮失败不崩） | P3-05 | `runner/model_runtime.py`、`tests/test_scoring_model_runtime.py` | 真实 `limit_up.pyz` 可跑；缺列行被统计且不中断整轮；单轮异常后下一轮恢复 |
| P3-08 | 分数段写入：追加帧（§5.4 字段）、5 秒全量重发、seq 连续、80% 申请切段并从 `start_seq` 续写 | P3-05、P3-02 | `runner/score_writer.py`、`tests/test_scoring_score_writer.py` | 帧字段齐全；重发不产生 seq 缺口；80% 触发切段且新段首帧 `start_seq` 正确 |
| P3-09 | 候选链路编排：按 operation 组合正式/候选进程（只换 Python / 只换因子 / 同时），候选参数隔离（段名、release、task） | P3-02~P3-08、P2-06 | `supervisor/process_manager.py`、`scoring/workflow.py` | 三种组合都能起停；只换 Python 时候选 Runner 绑正式因子段；只换因子时候选 Runner 必启动（D12） |
| P3-10 | FastAPI 生命周期接入：启动顺序（迁移→runtime_state→校验→起 supervisor→起正式链→核对→标 INTERRUPTED）、退出清理、恢复失败即启动失败 | P3-01、P3-03、P1-06 | `app/main.py`、`scoring/runtime_state.py`、`tests/test_scoring_startup_restore.py` | 启动顺序可断言；候选任务被标 `INTERRUPTED`；实际版本与 SQLite 不符时按 SQLite 重建（§12.3） |

## 6. 阶段四 · 共享内存和正式输出

| ID | 任务 | 依赖 | 涉及文件 | 验收 |
| --- | --- | --- | --- | --- |
| P4-01 | 分数段读取器：mmap 读追加帧、`score_consumer_state` 断点、缺口检测与告警、段切换跟随 | P3-08 | `scoring/score_consumer.py`、`tests/test_scoring_score_reader.py` | 重启后从断点续读；缺口只告警不崩溃；段切换后自动从新段 `start_seq` 读 |
| P4-02 | 正式结果消费：按 `release_id` 过滤（D5）、最新 key 覆盖、5 秒重发补齐、写 `strategy_score`（含 `release_id/task_id/activation_seq`） | P4-01、P1-06 | `scoring/score_consumer.py`、`scoring/runtime_state.py`、`tests/test_scoring_score_ingest.py` | 非当前 release 帧被丢弃；重发补齐后内存与库一致；同一 `(trade_date, ts_code)` 只留最新 |
| P4-03 | `strategy_score` schema 迁移与读取兼容：新增三列（默认值）、看板/回放读取路径不受影响 | P4-02 | `app/persistence/schema.py`、`app/board/sources.py`、`tests/test_board_sources.py`、`tests/test_persistence_schema.py` | 旧库迁移后旧行可读；看板列仍正确；回放不写库的行为不变 |
| P4-04 | 候选结果内存验证区：候选帧聚合（输出数量、缺失/无效比例、延迟、资源），与正式数据隔离 | P4-01 | `scoring/verification.py`、`tests/test_scoring_candidate_metrics.py` | 候选指标不进正式库；多轮聚合正确；任务终态后内存释放 |
| P4-05 | 阈值判定与 `validation_results` 落库：§7.3 常量阈值 + “连续 3 轮输出非空” + §7.5 盘后推进性判据 | P4-04、P1-03 | `scoring/verification.py`、`tests/test_scoring_thresholds.py` | 各阈值边界单测；盘后模式不使用新鲜度；`validation_results` 只存实际参与判定的指标 |
| P4-06 | 切换事务与激活边界：§8 的 SQLite 事务、消费者 `actual_release_id` 更新、旧段回收（等消费者位点） | P1-06、P4-02 | `scoring/runtime_state.py`、`scoring/score_consumer.py`、`tests/test_scoring_activation.py` | 事务原子性；切换瞬间不丢帧、不混写旧 release；旧段在消费者过位点后删除 |
| P4-07 | 旧链路下线：`QSG_SCORE_ENABLED` 灰度、双跑开关、移除 `signal_ingest` 进程内 `ScoreEngine` 生命周期与模型加载 | P4-02、P4-06 | `app/quote/signal_ingest.py`、`app/score/engine.py`、`app/score/algorithm.py`、`tests/test_signal_ingest.py` | 关闭新链路时旧行为可回退（灰度期）；默认走 Runner；无残留模型加载与线程 |

## 7. 阶段五 · 任务 API 和前端

| ID | 任务 | 依赖 | 涉及文件 | 验收 |
| --- | --- | --- | --- | --- |
| P5-01 | 查询接口：`GET /admin/scoring/runtime`、`tasks/{id}`、`tasks/{id}/logs`（分页），返回步骤/进程/段/指标 | P1-05、P1-07、P3-02 | `scoring/router_admin.py`、`tests/test_scoring_admin_read.py` | 字段与前端类型一致；不存在的 task 404；日志分页稳定 |
| P5-02 | 命令接口：`finish-observation`、`confirm`、`cancel`、`retry`、`rollback`（含 `skip_observation`），幂等与 409/422 语义 | P1-04、P1-05、P2-08 | `scoring/router_admin.py`、`scoring/workflow.py`、`tests/test_scoring_admin_commands.py` | 重复提交不重复起进程/切换；状态不允许时 409；回滚基线取当前 `actual_release_id` |
| P5-03 | 管理员权限与审计：`roles` 增加 `admin`，`/admin/scoring/*` 统一依赖校验，操作写审计 | P1-07 | `app/auth/*`、`scoring/router_admin.py`、`tests/test_scoring_admin_auth.py` | 非 admin 403、未登录 401；审计含 operator/operation/result/request_time |
| P5-04 | 前端版本管理页骨架：路由、入口链接、`scoringApi.ts`、`useScoringTasks`（1~2s 轮询、终态停止、错误退避） | P5-01 | `frontend/app/admin/scoring/page.tsx`、`frontend/lib/scoringApi.ts`、`frontend/lib/useScoringTasks.ts` | 页面可打开；未登录跳登录；轮询在终态停止；网络错误有提示且不狂刷 |
| P5-05 | 上传与静态校验展示：`.so`/`.pyz` 上传、哈希展示、校验结果、替换类型选择 | P5-04、P2-02~P2-05 | `frontend/components/scoring/UploadPanel.tsx` 等 | 大文件有进度/上限提示；失败原因可读；选择“只换因子/只换 Python/同时”后提交参数正确 |
| P5-06 | 状态面板：任务步骤时间线、正式/候选进程、共享内存新鲜度、验证指标、日志抽屉 | P5-01、P5-04 | `frontend/components/scoring/*` | 步骤状态色与后端枚举一一对应；指标缺失显示 `-` 而非 0；日志支持按级别过滤 |
| P5-07 | 操作按钮：结束观察、确认、取消、重试、回滚（含快速回滚） | P5-02、P5-06 | `frontend/components/scoring/TaskActions.tsx` | 二次确认；409 时不破坏页面状态；按钮可用性由任务状态驱动 |
| P5-08 | 回滚选择器：默认 `previous_release_id`、历史 release 列表（文件完整性/验证状态） | P5-02、P5-06 | `frontend/components/scoring/RollbackPanel.tsx` | 不可用 release 置灰并给出原因；选择后请求体正确 |

## 8. 阶段六 · 迁移和上线

| ID | 任务 | 依赖 | 涉及文件 | 验收 |
| --- | --- | --- | --- | --- |
| P6-01 | 双跑对照：新旧链路并行，按 `(trade_date, ts_code)` 比分数差异，输出一致率日报与告警 | P4-07 | `scoring/verification.py`、`scripts/`、运维文档 | 差异可追溯到 release/算法版本；一致率低于阈值告警 |
| P6-02 | 灰度切换正式输出：配置项选择“进程内打分 / Runner 正式输出”，可随时回退 | P6-01 | `app/quote/signal_ingest.py`、`.env.example`、`scripts/` | 切换不需要改代码；回退后看板数据来源可解释 |
| P6-03 | 部署与运维：控制库路径、`runtime/` 目录、supervisor token、日志轮转、systemd/脚本更新、`.env.example` 增补 | P1-01、P2-07、P3-10 | `scripts/qsg-service.sh`、`.env.example`、`docs/operations_manual.md` | 全新机器按文档一次部署成功；重启/断电后状态收敛 |
| P6-04 | 旧实现下线：删除进程内 `ScoreEngine` 实时路径、旧 `worker` 残留、ADR/旧文档标注 | P6-02 | `app/score/*`、`app/quote/signal_ingest.py`、`docs/adr/0003-*`、`docs/design/score/in-memory-score-no-compat-plan.md` | 仓库内无死代码引用；旧文档顶部已有 superseded 标记 |
| P6-05 | 验收演练：按设计 §15 清单执行升级/回滚/崩溃恢复/盘后流程，记录结论 | P5-07、P6-03 | `docs/` 演练记录 | 设计 §15 的 33 项测试全部有结论；遗留问题建 issue |

## 9. 依赖关系与并行波次

```text
波次 1（可 5 人并行）
  P1-01  P1-02  P1-03  P2-01  P3-04[rust]  P5-04(仅骨架 + mock)
波次 2
  P1-04  P1-06  P2-02  P2-03  P3-01
波次 3
  P1-05  P2-04  P2-07  P3-02  P3-05
波次 4
  P1-07  P2-05  P3-03
波次 5
  P2-06  P3-06  P3-08
波次 6
  P1-08  P2-08  P3-07
波次 7
  P3-09  P3-10  P4-01  P5-01
波次 8
  P4-02  P5-02  P5-03
波次 9
  P4-03  P4-04  P5-04
波次 10
  P4-05  P4-06  P5-05  P5-06
波次 11
  P4-07  P5-07  P5-08
波次 12
  P6-01 → P6-02 → P6-03 → P6-04 → P6-05
```

同一波次内的任务无相互依赖，可并行；`P5-04` 只先做骨架和轮询 hook，真实数据等 `P5-01`。
`P3-04[rust]` 不依赖 Python 侧任何任务，建议最早开工，避免卡住"按 manifest 起因子进程"。

关键路径：`P1-01 → P1-04/P1-05 → P2-08 → P3-01/P3-05 → P3-08 → P4-01/P4-02 → P4-06 → P5-07 → P6-05`。

## 10. 测试矩阵映射（设计 §15 → 任务）

| 设计 §15 用例 | 覆盖任务 |
| --- | --- |
| 只替换 `.so` / 只替换 Python / 同时替换 | P3-09、P6-05 |
| 暂存区同名重传、文件名映射失败、哈希错误、ABI 不兼容 | P2-02~P2-04 |
| `.pyz` 入口错误、模型文件缺失 | P2-05 |
| 因子缺失填 0、缺失比例超阈值 | P3-06、P4-05 |
| Runner 崩溃、因子进程崩溃、有限重启 | P3-03、P3-09 |
| 共享内存停止更新、槽位变化（ver 向量） | P3-06、P4-05 |
| 分数序列缺口、全量重发、80% 切段 | P3-08、P4-01 |
| CPU/内存/延迟超阈值、连续 3 轮输出为空 | P4-05 |
| 手动结束观察、观察超时、30 分钟未确认 | P5-02、P4-05 |
| 重复确认/取消/重试/回滚 | P1-04、P5-02 |
| 切换中断、FastAPI 正常/异常退出、重启恢复 | P3-10、P4-06、P6-05 |
| SQLite 与现场版本不一致 | P3-10 |
| 回滚成功、回滚目标验证失败、快速回滚 | P5-02、P6-05 |
| 非交易时段验证（replay 推进判据） | P4-05、P6-05 |

## 11. 待定的实施参数（开工前需确认，均可先取默认值）

| 参数 | 建议默认 | 影响任务 |
| --- | --- | --- |
| 控制库路径 | `/nas/qsg_monitor/state/scoring_control.db` | P1-01、P6-03 |
| `runtime/` 根目录 | `/nas/qsg_monitor/runtime` | P2-07、P6-03 |
| 上传大小上限 | 单文件 200MB（`limit_up.pyz` 含 numpy/pandas/xgboost，需实测确认） | P2-02 |
| `.so` 校验实现 | 独立 Rust 校验 bin（`cargo` 侧新增），supervisor 调用 | P2-04 |
| supervisor token 存放 | 进程启动时生成，经环境变量传给子进程，不落盘 | P3-01 |
| 盘后 replay 数据源 | 当日 MDBX 目录；缺失时回退最近交易日；都没有则失败 | P4-05、P3-03 |
| 旧链路灰度开关名 | `QSG_SCORING_RUNTIME=runner|in_process` | P4-07、P6-02 |

## 12. 第一波完成记录（2026-10-18）

波次 1 的五个任务已完成（只新增/改动代码，未触及既有行情与前端逻辑）。

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P1-01 | `service/app/scoring/control_db.py`、`migrations/001_init.sql` | `tests/test_scoring_control_db.py`（10 例）：13 表齐全、迁移幂等、WAL、单例约束、外键级联、事务回滚 |
| P1-02 | `service/app/scoring/releases.py` | `tests/test_scoring_manifest.py`（20 例）：三类 manifest 往返、未知字段/坏 UUID/坏哈希/路径穿越/顺序/ABI/绑定不一致 |
| P1-03 | `service/app/scoring/contracts.py` | `tests/test_scoring_contracts.py`（9 例）：8 因子顺序、帧字段顺序、D1 缺失填 0 + `skip_invalid=True`、5s 重发/80% 切段常量 |
| P2-01 | `service/tests/fixtures/scoring/build_fixtures.py`、`service/tests/conftest.py` | `tests/test_scoring_fixtures.py`（10 例）：确定性 `.pyz`（同字节同哈希）、5 种行为模式、`ctypes` 加载 `.so` 探针 |
| P3-04 | `qsg-aggregation/crates/factor-live/src/manifest.rs`、`main.rs` 的 `--manifest` | `cargo test -p factor-live --bin qsg-signal-live`（7 例）；CLI 冒烟：manifest 与 `--signal` 互斥、缺失文件报错、旧 `--signal` 仍可用 |

实施中的偏差与决定：

- P1-03 的契约常量落在 `contracts.py` 而非 `schemas.py`：`schemas.py` 保留给 FastAPI 请求/响应模型，
  `contracts.py` 无 FastAPI 依赖，Runner 可直接 import（§1 模块地图已同步）。
- `factor_store.FACTOR_SIGNALS` 改为引用 `contracts.FACTOR_NAMES`，去掉重复字符串（P1-03 的“杜绝散落字符串”）。
- `.so` 夹具只是 ABI 探针替身（导出 `qsg_abi_version`/`qsg_factor_name`），真实 ABI 校验留给 P2-04 的 Rust 校验 bin。
- Rust 侧未安装 `rustfmt`，本波次未做格式化检查；`cargo test`/`cargo build` 无警告。

已知无关噪声：工作区存在其他人未提交的行情/前端改动（`quote/control.py`、`mdbx_source.py`、`frontend/*`），
全量 `pytest` 有 17 个失败集中在这些模块，与本波次改动无关；本波次相关测试 56 例（Python 49 + Rust 7）全部通过。

## 13. 第二~五波完成记录（2026-10-18）

波次 2~5 全部完成。

### 13.1 波次 2（P1-04 / P1-06 / P2-02 / P2-03 / P3-01）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P1-04 | `service/app/scoring/workflow.py` | `tests/test_scoring_workflow.py`（18 例）：12 状态迁移表、12 步骤固定顺序、只换因子/只换打分的 `SKIPPED` 规划、单活跃任务（`BEGIN IMMEDIATE`）、3 次重试、`SWITCHING` 期间拒绝取消、重试从首个未成功步骤续跑 |
| P1-06 | `service/app/scoring/runtime_state.py` | `tests/test_scoring_runtime_state.py`：单例读写、`activate()` 原子换段（previous/actual/candidate + `activation_seq`/`generation` 递增）、强制态、无候选激活 |
| P2-02 | `service/app/scoring/uploads.py` | `tests/test_scoring_uploads.py`（16 例）：流式落盘 + SHA-256、200MB 上限（`QSG_SCORING_MAX_UPLOAD_BYTES`）、`.part` 原子改名、`.pyz` zip 结构与路径穿越检查、`upload-manifest.json` |
| P2-03 | `service/app/scoring/aliases.py` | `tests/test_scoring_aliases.py`：文件名→因子名、单层 `.so` 校验、唯一因子名、启停、8 条初始别名 |
| P3-01 | `service/app/supervisor/{control_server,__main__}.py` | `tests/test_scoring_supervisor.py`（11 例）：127.0.0.1 + Bearer 令牌、`/status` `/start` `/stop` `/heartbeat` `/shutdown`、同 pid 幂等、异 pid 409、`ppid` 看护 |

另随本波次落地：`service/app/scoring/{auth,schemas,router_admin}.py`（`POST /admin/scoring/uploads`、`require_admin` 403、413/400/404 映射），
`app/main.py` 注册 `scoring_admin_router`；`control_db.connect` 增加 `check_same_thread=False`（TestClient 线程池）；
`pyproject.toml` 增 `python-multipart>=0.0.9`。

### 13.2 波次 3（P1-05 / P2-04 / P2-07 / P3-02 / P3-05）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P1-05 | `service/app/scoring/executor.py` | `tests/test_scoring_executor.py`（10 例）：1/5/15s 退避、最多 3 次、临时/永久失败区分、缺 handler 即停（不跳过）、终态拒绝执行 |
| P2-04 | `qsg-aggregation/crates/factor-validate/`（bin `qsg-factor-validate`） | 6 个 Rust 单测：纯 Rust SHA-256 向量、ELF64 边界检查、`.dynsym` 必需符号、`--compact` JSON；`app/scoring/validator.py` + `tests/test_scoring_validator.py`（9 例）经子进程调用 |
| P2-07 | `service/app/scoring/layout.py` | `tests/test_scoring_layout.py`：staging/releases/artifacts/expanded/logs/runner/segments/audit 布局、路径越界拒绝、原子 JSON、只读封存/解封、删除 |
| P3-02 | `service/app/supervisor/segment_manager.py` | `tests/test_scoring_segment_manager.py`：命名契约、`O_CREAT|O_EXCL`、因子表头 `FSA1|1|count|size`、分数段头、`score_segments` 落库、flink 与段文件分离、按任务清理 |
| P3-05 | `service/app/runner/{config,__main__}.py` | `tests/test_scoring_runner.py`（12 例）：`runner-config.json` 未知字段拒绝、心跳失败不退出、信号优雅退出、supervisor 不可达报错 |

实现要点/偏差：

- 段文件与 flink 必须分开写：初版把 flink 写到 `/dev/shm/<name>` 覆盖了段头（已修正为
  `runtime/segments/<name>.flink`，内容为段名；`resolve_segment_path` 同时接受绝对段路径/flink/段名）。
- `score_segments` 表没有 `seq/frame_size/shm_path/deleted_at` 列（P1-01 DDL 为准），落库字段改为
  `segment_id/task_id/release_id/role/shared_memory_name/start_seq/capacity/status/closed_at`。
- Runner 未直接读 SQLite：supervisor 地址与令牌由启动参数/环境变量注入（`QSG_SUPERVISOR_URL`/`QSG_SUPERVISOR_TOKEN`）。
- `factor_segment_ready()` 用「表头合法 + 至少一个槽位 `ver != 0`」判定就绪；P3-03 未接真实 `qsg-signal-live`
  （需跨仓库 `FactorTable::open_existing(name)`，见 13.4）。

### 13.3 波次 4（P1-07 / P2-05 / P3-03）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P1-07 | `service/app/scoring/audit.py` | `tests/test_scoring_audit.py`（6 例）：有任务事件写 `task_logs(event_type=audit.*)`、无任务事件写 `runtime/audit/audit-YYYY-MM-DD.jsonl`、按任务/动作过滤、JSON 日志含 task_id/actor、重复配置不叠加 handler |
| P2-05 | `service/app/scoring/{pyz.py,_pyz_probe.py}` | `tests/test_scoring_pyz.py`（11 例）：zip 穿越拒绝、`expanded/sha256-*` 幂等解压、一次性子进程 `load_model`/`predict`/契约校验、ok/empty/crash/bad_entry/no_model 五种模式 |
| P3-03 | `service/app/supervisor/process_manager.py` | `tests/test_scoring_process_manager.py`（10 例）：启动/重复拒绝/SIGTERM→SIGKILL/崩溃回收/重启/就绪轮询、`runtime_instances` 落库与 `process.*` 日志 |

实现要点：

- 审计不新增表（保持设计 §10 的 12 张业务表）：任务内操作落 `task_logs`，无任务操作落 JSONL；
  `details_json` 统一带 `actor/target/task_id/step`。
- `.pyz` 校验必须走 `python -I app/scoring/_pyz_probe.py` 子进程（D7）；FastAPI 进程不 import 算法包。
- 主动 `stop()` 一律记 `STOPPED`（退出码可能是 `-15`），崩溃判定只在 `reap()` 里做。

### 13.4 波次 5（P2-06 / P3-06 / P3-08）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P3-06 | `service/app/runner/factor_snapshot.py` | `tests/test_scoring_factor_snapshot.py`（10 例）：表头校验、槽位 `ver/key_len/payload_len/key/payload` 解析、奇 ver/零 ver/坏 JSON 丢弃、读中复读、全表 ver BLAKE2b 签名、V1≠V2 重试一次 |
| P3-08 | `service/app/runner/score_writer.py` | `tests/test_scoring_score_writer.py`（6 例）：seq 递增、环形覆盖、业务 key 保留最新、5s 全量重发、帧可被 `segments.unpack_frame` 回读 |
| P2-06 | `service/app/scoring/release_builder.py` | `tests/test_scoring_release_builder.py`（8 例）：8 因子齐全校验、按名落盘 + SHA-256、目录封存、combined 绑定 + `releases` 落库、重名拒绝、启动期哈希校验能发现篡改 |

实现要点：`releases` 表一行代表一个 combined release（DDL 中 `factor_release_id`/`score_release_id` 均 NOT NULL），
因此因子/打分单独构建只落盘不落库，`combine_releases()` 才写库并封存。

跨仓库缺口（阻塞 P3-03 接真实因子进程、P3-09）：hlib `FactorTable` 只有 `create()`（自生成
`/qsg_factors_<pid>_<nanos>` + 写 flink），**没有按 supervisor 指定名字打开/创建**的 API。
需要在 `hlib_rs` 增加 `FactorTable::open_existing(flink_path)`（或 `create_named(name)`），
否则 `runtime_state.active_factor_segment` 与真实段名无法对齐（D3/D10）。

### 13.5 当前测试规模

`pytest tests/test_scoring_*.py`：**234 例全部通过**（波次 1 的 49 例 + 波次 2~5 新增 185 例）；
Rust `factor-validate` 6 例、`factor-live` 7 例通过。全量 `service` 测试仍有他人未提交改动
（`quote/control.py`、`mdbx_source.py`、`signal_ingest.py`、`frontend/*`）导致的 17 个失败，与本工作无关。

## 14. 第六~七波完成记录（2026-10-18，进行中）

### 14.1 波次 6（P1-08 / P2-08 / P3-07）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P3-07 | `service/app/runner/model_runtime.py` | `tests/test_scoring_model_runtime.py`（10 例）：`expanded/<sha256>/` 导入、`load_model` 入口与契约版本、缺失因子填 0（D1）、恒 `skip_invalid=True`、空输出/行数不符/NaN/缺列/predict 抛错 |
| P1-08 | `service/app/scoring/init_release.py`（`python -m app.scoring.init_release`） | `tests/test_scoring_init_release.py`（8 例）：8 因子解析+ABI 校验、`.pyz` 解压+契约校验、构建 combined release、登记别名、写 `runtime_state`、重复初始化需 `--force`、`--dry-run` 零写入、缺/非法/未登记构件拒绝 |
| P2-08 | `service/app/scoring/tasks.py` + `POST /admin/scoring/tasks` | `tests/test_scoring_tasks.py`（14 例）：升级/回滚任务、12 步计划 SKIPPED 规则、上传会话登记（`task_logs.event_type=task.uploads`）、缺因子/未知会话/并发任务 400/404/409、**增量因子上传与基线合并/同名覆盖** |

实现要点：

- `aliases.ensure_initial_aliases()` 补齐 D11 的 8 条默认映射（幂等、不覆盖自定义），初始化命令与建任务路径都调用。
- `uploads` 增加 `list_session_files()` 与 manifest 的 `factor_files` 映射：`upload_sessions` 只有单列
  `factor_file_path`，无法表达 8 个 `.so`，完整集合以会话目录 + manifest 为准。
- 建任务只做控制面动作，不校验 `.so` 内容、不建段、不起进程；构件校验/构建留给 `validate_*`/`build_release` 步骤。
- `model_runtime` 修掉模块缓存污染：导入前清掉 `sys.modules` 中 `__file__` 不在目标 `expanded/` 下的同名模块，并把目标目录插到 `sys.path` 最前。

### 14.2 波次 7（P3-09 / P3-10 / P4-01 / P5-01）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P3-09 | `service/app/supervisor/chain.py` | `tests/test_scoring_chain.py`（4 例）：建段+写 `runner-config.json`（幂等）、先因子后 Runner 的启动顺序、`--segment-name`/supervisor 环境注入、就绪超时回收因子进程、进程落库 |
| P3-10 | `service/app/scoring/lifecycle.py` + `app/main.py` lifespan | `tests/test_scoring_lifecycle.py`（4 例）：控制库初始化、`QSG_SCORING_ENABLED=0` 跳过、正式版本未登记报错、控制库不可写时不阻断启动 |
| P4-01 | `service/app/scoring/score_reader.py` | `tests/test_scoring_score_reader.py`（5 例）：增量 `poll()` 位点、环形覆盖 `overrun/skipped`、业务 key 最新值、缺失/截断拒绝、`base_seq` 起点 |
| P5-01 | `GET /admin/scoring/{state,releases,tasks/{id},aliases}` | `tests/test_scoring_admin_queries.py`（5 例）：状态/版本列表/任务详情（步骤+日志）/别名列表、非法 limit 400、未知任务 404 |

实现要点：

- 读者每次扫描全段并按 `seq` 排序，只返回 `seq > last_seq`；首帧 `seq` 跳变即 `overrun=True`，
  业务层依赖写端 5s 全量重发兜底，不做重传协商。
- 查询接口只读控制库，不触碰 supervisor 进程状态（进程级状态留给 P5-06 状态面板经 supervisor `/status` 获取）。
- 链路编排只依赖 `ProcessManager`，测试用注入 `spawn` 的假进程；真实启动由 supervisor 在部署环境完成。
- 当前测试规模：`pytest tests/test_scoring_*.py` **281 例全部通过**。

### 14.3 跨仓库解阻（hlib 段命名）

已解除 13.4 的阻塞：

- `hlib_rs/src/qsg-signal-live/src/factor_table.rs`：新增 `FactorTable::create_named(shm_name, flink_path, slot_count, slot_size)`
  （校验名字字符集、清理同名旧段、写 flink），`create()` 改为生成自动名后调用它；新增命名/非法名单测。
- `sink.rs`：新增 `SignalSink::create_named_with()`；`host.rs` 的 `HostParams` 增加 `segment_name: Option<String>`。
- `hlib_rs/src/qsg-signal-live/src/main.rs` 与 `qsg-aggregation/crates/factor-live/src/main.rs`：新增 `--segment-name`。
- 验证：`cargo test -p qsg-signal-live --lib` 26 例通过；`cargo test -p factor-live --bins` 7 例通过。

这样 supervisor 可以用 D10 的固定段名 `qsg_factors_<role>_<task_id>` 建段，并让因子进程用同名
`--segment-name` 打开/重建，`runtime_state` 与真实段名可对齐。

### 14.4 下一步

按 §9 继续 **W8**：`P4-02`（正式结果消费写 `strategy_score`）、`P5-02`（启动/停止/取消等命令接口）、
`P5-03`（admin 权限与审计补全）；随后 W9 `P4-03 P4-04 P5-04`。


---

## 15. 第八~十二波完成记录（2026-10-20）

| 任务 | 产物 | 验证 |
| --- | --- | --- |
| P4-02 | `app/scoring/score_consumer.py` | `tests/test_scoring_score_ingest.py`（6 例）：按内存 `actual_release_id` 过滤（D5）、业务 key 取最新、`strategy_score` 幂等 upsert、异版本帧不写库 |
| P4-03 | `app/persistence/schema.py` 增 `release_id/task_id/activation_seq` | `tests/test_scoring_strategy_score_schema.py`（2 例）：新库 DDL + 旧库 ALTER 幂等 |
| P4-04 | `app/scoring/verification.py`（`CandidateVerifier`/`RoundMetrics`） | `tests/test_scoring_candidate_metrics.py`（6 例）：p95、连续非空、窗口、只聚合不落正式表 |
| P4-05 | 同文件 `evaluate()`/`record_outcome()` + `contracts.py` 阈值常量 | `tests/test_scoring_thresholds.py`（10 例）：缺失率/无效输出/p95/资源/新鲜度（盘后跳过）/30 分钟窗口/`validation_results` 落库 |
| P4-06 | `app/scoring/activation.py` | `tests/test_scoring_activation.py`（5 例）：`runtime_state` 指针 + 任务 `SUCCEEDED` 同事务、幂等确认、旧段待消费者过位点后删除 |
| P4-07 | `app/scoring/cutover.py` | `tests/test_scoring_cutover.py`（5 例）：旧链路 env 开关、正式段存在性、候选阻断、审计 `scoring.cutover` |
| P5-02 | `app/scoring/commands.py` + 4 个任务命令 endpoint + 回滚 endpoint | `tests/test_scoring_admin_commands.py`（10 例）：结束观察/确认/取消/重试/回滚、幂等、404/409/422 |
| P5-03 | `app/auth/fixtures.py` 增 admin、命令层统一审计 `audit.task.*` | 同测试：403/401、`operator/operation/result/request_time` 审计字段。**当前整体权限未落地，默认 `QSG_SCORING_REQUIRE_ADMIN=0`（仅要求登录）；置 1 恢复 admin 403** |
| P5-04~P5-08 | `frontend/app/admin/{page.tsx,scoring/page.tsx}`、`components/scoring/{UploadPanel,StatusPanel,TaskActions,TaskLogsPanel,RollbackPanel}.tsx`、`lib/{scoringApi,scoringTypes,useScoringTask}.ts` | `npx tsc --noEmit` 通过；未登录跳转、上传进度/200MB 预检、替换类型（同时/只因子/只 Python）、任务日志级别过滤与分页、进程/段/心跳面板、回滚默认上一版本与不可用原因 |
| P6-01 | `service/scripts/scoring_dual_run_report.py` | 双跑日报 JSON：compared/consistent/missing/diff，一致率 <98% 告警 |
| P6-02/P6-03/P6-04 | `docs/design/score/scoring-cutover-runbook.md`、`service/bin/qsg_scoring_launcher.sh` | 灰度表、环境变量基线、部署/重启收敛步骤、旧链路下线顺序 |
| P6-05 | `docs/design/score/scoring-acceptance-checklist.md` | 38 项（设计 §15 全量 + 2 项补充）逐项标注自动化证据/待真实环境演练 |

### 15.1 与计划的偏差（需在验收时确认）

1. **P4-07 已完成灰度开关**：`signal_ingest.py` 新增 `QSG_SCORING_RUNTIME=runner|in_process`
   （默认 `in_process` 保持双跑期旧行为；`runner` 时即使 `QSG_SCORE_ENABLED=1` 也不构造
   `ScoreEngine`/不加载模型，可随时回退），测试见 `tests/test_scoring_legacy_switch.py`。
   彻底删除旧 `ScoreEngine` 代码仍留到 P6-04（先摘调用点，再删 engine）。
2. **P5-04 入口只在 `/admin`**：新增 `frontend/app/admin/page.tsx` 作为管理控制台入口，
   链接到 `/admin/scoring`；主站导航（`frontend/app/page.tsx` 等）仍处于他人未提交状态，
   未在其上加入口。
3. **P6-05 只完成自动化部分**：真实 NAS / 行情 replay / 真实 `limit_up.pyz` 的 10 项标记为“待执行”，
   清单已给演练步骤与记录模板。
4. **TaskDetail 与观测分离**：`GET /tasks/{id}/validation` 直接返回
   `validation_results` 行；进程/段/心跳由新增 `GET /admin/scoring/runtime` 提供
   （supervisor `/status` + `runtime_instances` + 段文件 mtime），未把大对象塞进任务详情。

---

## 16. P0 端到端编排接入（2026-10-21）

阶段一~六把库、接口、页面做齐后，实际链路仍停在 `CREATED`：`Chain` 没有调用方、
12 步没有 handler、消费者/恢复/切段未接线。本节记录补做的 P0 闭环。

### 16.1 交付物

| 模块 | 产物 | 验证 |
| --- | --- | --- |
| supervisor 编排 | `app/supervisor/chain_registry.py`、`client.py`、`control_server.py` | `tests/test_supervisor_chain_registry.py`（6 例）：启动/停止/幂等、release 不匹配拒绝、HTTP `/chains/*`、`/chains/stop-role`、`/chains/rotate-score`、`/validate/factor` |
| 12 步 handler | `app/scoring/handlers.py` | `tests/test_scoring_orchestration.py`（3 例）：上传→构建 release、候选起停/候选段登记、验证→激活 |
| 后台 driver | `app/scoring/task_runner.py` + `lifecycle` 接线 | 同上：`TaskRunner.run_once` 跑完全部步骤；启动恢复把未结束任务标 `INTERRUPTED` |
| 正式消费常驻 | `app/scoring/consumer_runtime.py` | `tests/test_scoring_consumer_runtime.py`（2 例）：按正式段写 `strategy_score`、过滤异版本帧、启动恢复 |
| Runner 推理 | `app/runner/pipeline.py` + `__main__.py` 接线 | `tests/test_scoring_pipeline.py`（4 例）：因子段展开 `signal.field` → `predict` → 分数段；`--no-inference` 保留纯心跳模式 |
| 恢复/自动重建 | `lifecycle.startup_scoring()` | 启动时标中断、按 `runtime_state` 重建正式链（需 `QSG_SUPERVISOR_URL`）、按 `last_seq` 续读由读者位点天然满足 |
| D7 校验 | supervisor `/validate/{factor,score}` | 校验命令在 supervisor 进程发一次性子进程；FastAPI 仅在无 supervisor 的单测里本地执行 |
| 真实构件 | `tests/test_scoring_real_pyz.py`（默认跳过） | `QSG_REAL_PYZ=... pytest tests/test_scoring_real_pyz.py`：真实 112MB `.pyz` 解压、探针校验 2 行、加载 65 列模型并预测 1 行 |
| 80% 切段 | `ChainRegistry.rotate_score()` + Runner `fill_ratio` | 新段登记 `score_segments`，同步 `runtime_state.active/candidate_score_segment`，Runner 换 writer |
| 查询补全 | `GET /admin/scoring/tasks/{id}/logs` | `tests/test_scoring_admin_queries.py`（+1 例）：分页/级别过滤/404/400；前端 `scoringApi.getTaskLogs` |
| 运行观测 | `GET /admin/scoring/runtime` | 同测试（+1 例）：active/candidate 段标记、段文件缺失返回 `null` 而非 0、supervisor 不可达降级；前端进程/心跳/段新鲜度面板 |
| 前端联调修复 | `frontend/lib/scoringApi.ts`、`UploadPanel.tsx` | 修正后端契约：上传字段用 `factor`/`score` + `upload_session_id`，创建任务带 `operation` 和 `*_upload_session_id`；此前 `kind/file` 与短键会直接 422 |

### 16.2 关键实现决定

1. **supervisor 真正拥有进程**：`ChainRegistry` 在 supervisor 进程内持有 `Chain`，
   FastAPI 只发 HTTP 命令；`/start` 仍保留给 Runner 自登记/心跳。
2. **release 解析在 supervisor**：FastAPI 只传 `task_id/role/release_id/date/段名覆盖`，
   supervisor 自己读 factor/score/combined manifest、解压 `.pyz`、建段。
3. **段名支持覆盖**：重启恢复用 `runtime_state` 里的正式段名启动，避免新任务 UUID
   生成新段；候选仍用 D10 的 `qsg_*_<role>_<task_id>` 规则。
4. **正式链重建只在配置了 `QSG_SUPERVISOR_URL` 时尝试**，失败只 warning，不阻断看板。
5. **切换后停旧正式链**：`stop_main_chains()` 停 `role=main`，候选进程继续写候选段；
   消费者已指向候选段，重启时再按新段重建正式链（避免两个 writer 写同段）。
6. **确认/激活后消费者立即换段**：命令层与 handler 调 `consumer_runtime.notify_activation()`；
   `ConsumerRuntime` 另有 5s 兜底同步，防止漏调。
7. **Runner 轮次内完成推理**：`InferencePipeline.step()` 读稳定快照、缺因子填 0、
   写帧；输出为空/行数不符只记错误，不中断心跳；模型/段初始化失败退出码 4。
8. **80% 切段由 Runner 申请**：supervisor 建下一段并返回段名，Runner 关闭旧 writer、
   打开新段；因子段与模型不变。
9. **推理输入按模型契约展开**：`ModelRuntime.load()` 从 `contract.input.feature_names`
   去掉 12 个 `x_*` 交叉特征得到 65 个原始因子列；`rows_from_reading()` 把 SignalData
   的 `values` 展开为 `signal.field`（同时保留裸 `signal` 兼容旧夹具），真实模型内部
   再构造交叉特征。模型路径 `"model"` 相对 `expanded/` 解析，不依赖进程 cwd。
10. **验证位点续读**：`score_consumer_state.last_seq` 按 `(main, segment)` 落库，消费者
    重启从上次 seq 继续；段重建导致 seq 归零时自动从头读。

### 16.3 当前边界与未完成

- **真实构件已验证、真实链路未演练**：真实 `limit_up.pyz`（112MB/65 输入列）已通过
  解压、探针校验和 `ModelRuntime` 预测；但 NAS 控制库、MDBX replay、真实因子 `.so`
  与 supervisor 全链路起停仍需运维窗口，P6-05 的 10 项演练未执行。
- **`cleanup_old_runtime` 无独立 handler**：激活成功时 `workflow.mark_succeeded()` 已把
  该步置 `SUCCEEDED`；旧段实际删除仍由 `activation.cleanup_old_runtime()` 的调用方决定
  （当前未删除共享内存，保留供消费者过位点）。
- **候选转正仍是逻辑切换**：不重启候选进程为 `role=main`；正式链在下次启动恢复时
  按新段重建。若要求进程角色立即变更，需要新增 supervisor `promote`（停止双 writer 风险）。
- **主站导航入口、P6-04 旧 `ScoreEngine` 删除**仍受他人未合并改动制约，未在本轮触碰；
  `/admin` 页已有入口。
- **运行观测的段新鲜度用 mtime**：避免每 2s 扫描整个段；若需精确“最后业务帧时间”，
  应让 Runner 心跳携带 `last_seq/produced_at`（当前未做）。

### 16.4 验证命令

```bash
cd service
.venv/bin/python -m pytest tests/test_scoring_*.py tests/test_supervisor_*.py -q
# 358 passed（含本轮新增 orchestration/pipeline/consumer_runtime/supervisor/runtime、
# upload→create-task HTTP 契约，以及 admin 角色开关用例）
# 真实 pyz：QSG_REAL_PYZ=/home/liuhong/download/limit_up.pyz pytest tests/test_scoring_real_pyz.py -q
.venv/bin/python -m pytest tests -q
# 736 passed, 17 failed（17 项均为他人未提交 quote/mdbx/frontend 改动，与本轮无关）
cd ../frontend && npx tsc --noEmit   # 无输出
```

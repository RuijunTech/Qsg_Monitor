# 打分版本切换 · 验收演练清单（P6-05）

> 对应设计 §15。填写规则：
> - `A`＝已由自动化测试覆盖（附用例）；
> - `R`＝需真实环境演练（NAS、真实 `limit_up.pyz`、行情 replay）；
> - `结论` 一栏演练后填 `通过 / 不通过 / 阻塞`，不通过必须建 issue 并写原因。
>
> 演练环境最低要求：`QSG_SCORING_ENABLED=1`、控制库可写、`QSG_SHM_DIR` 可写、
> `qsg-factor-validate` 已构建、一个真实交易日 MDBX 回放目录。
>
> 2026-10-21 本机已用真实 `/home/liuhong/download/limit_up.pyz` 完成解压、D7 探针
> （2 行）与 65 列模型预测（`score=50.0`、`seal_prob≈0.681`）；整链仍待 NAS/replay。

## 1. 构件替换与校验

| # | 场景 | 类型 | 自动化证据 / 演练步骤 | 结论 |
| --- | --- | --- | --- | --- |
| 1 | 只替换 `.so` | R | 上传待替换的 `.so`（可 1 个，未上传的沿用当前正式版本），`score_changed=false`；确认 `validate_score=SKIPPED` 但候选 Runner 启动并绑正式因子段（D12） | 待执行 |
| 2 | 只替换 Python | R | 只上传 `.pyz`；候选 Runner 绑正式因子段运行 | 待执行 |
| 3 | 同时替换 | R | 同时上传两类构件；候选因子段 + 候选 Runner | 待执行 |
| 4 | 不上传其中一个组件 | A | `tests/test_scoring_tasks.py`：只传一类会话也能建任务，另一类沿用正式版本 | 通过 |
| 5 | 暂存区同名文件重新上传 | A | `tests/test_scoring_uploads.py`：SHA 更新、旧文件清理、`.part` 原子改名 | 通过 |
| 6 | 文件名映射失败 | A | `tests/test_scoring_aliases.py`、`test_scoring_init_release.py`：未登记文件名报错 | 通过 |
| 7 | 哈希错误 | A | `tests/test_scoring_validator.py`、`test_scoring_pyz.py`：SHA 不一致拒绝 | 通过 |
| 8 | ABI 不兼容 | A | `tests/test_scoring_validator.py`：ABI 版本/符号缺失拒绝 | 通过 |
| 9 | `.pyz` 入口错误 / 模型缺失 | A | `tests/test_scoring_pyz.py`：`bad_entry` / `no_model` 夹具失败 | 通过 |

## 2. 因子读取与分数写入

| # | 场景 | 类型 | 自动化证据 / 演练步骤 | 结论 |
| --- | --- | --- | --- | --- |
| 10 | 因子缺失填 `0` | A | `tests/test_scoring_model_runtime.py`：缺失列填 0 且仍 `skip_invalid=True` | 通过 |
| 11 | 缺失比例超阈值 | A | `tests/test_scoring_thresholds.py`：`missing_ratio > 5%` FAIL | 通过 |
| 12 | 共享内存停止更新 | A | `tests/test_scoring_factor_snapshot.py`：版本签名不变/超时不更新 | 通过 |
| 13 | 共享内存槽位变化 | A | 同上：`ver` 向量签名变化 → 重试一次后报无效快照 | 通过 |
| 14 | 分数序列缺口 | A | `tests/test_scoring_score_reader.py`：`seq` 跳变标 `overrun` | 通过 |
| 15 | 分数全量重发 | A | `tests/test_scoring_score_writer.py`：5s 重发、业务 key 最新值 | 通过 |
| 16 | 分数段达到 80% | R | **已废弃（槽位布局不回绕，不再轮转）**；改为验证“同一 key 固定槽位、更新不覆盖其他股票” | — |
| 17 | 非 `actual_release_id` 帧被丢弃 | A | `tests/test_scoring_score_ingest.py`：异版本帧 `release_mismatch` 不写库 | 通过 |

## 3. 进程与验证

| # | 场景 | 类型 | 自动化证据 / 演练步骤 | 结论 |
| --- | --- | --- | --- | --- |
| 18 | Python Runner 崩溃 | A | `tests/test_scoring_process_manager.py`：`reap()` 判定退出码、有限重启 | 通过 |
| 19 | 因子进程崩溃 | A | 同上 + `tests/test_scoring_chain.py`：启动失败回收已起进程 | 通过 |
| 20 | 进程有限重启 | A | `test_scoring_executor.py`：1/5/15s、最多 3 次 | 通过 |
| 21 | CPU/内存/延迟超阈值 | A | `tests/test_scoring_thresholds.py`：p95/CPU/内存边界 | 通过 |
| 22 | 输出连续 3 轮为空 | A | 同上：`consecutive_nonempty` 判定 | 通过 |
| 23 | 候选验证失败 | R | 用 `crash` pyz 建任务，确认任务 FAILED、正式输出不受影响 | 待执行 |
| 24 | 手动结束观察 | A | `tests/test_scoring_admin_commands.py`：VERIFYING → READY_TO_SWITCH | 通过 |
| 25 | 观察超时 / 30 分钟未确认 | A | `tests/test_scoring_thresholds.py`：`window_exceeded` 失败；确认超时由 workflow 记录 | 通过 |
| 26 | 非交易时段 replay 判据 | R | 盘后用当日 MDBX 回放；无数据时按最近交易日，再缺则任务失败（D8） | 待执行 |

## 4. 切换、回滚与恢复

| # | 场景 | 类型 | 自动化证据 / 演练步骤 | 结论 |
| --- | --- | --- | --- | --- |
| 27 | 重复确认/取消/重试/回滚 | A | `tests/test_scoring_admin_commands.py`：重复命令幂等 200 / 冲突 409 | 通过 |
| 28 | 切换中断 | A | `tests/test_scoring_activation.py`：原子事务、重复确认不二次递增 `activation_seq` | 通过 |
| 29 | FastAPI 正常退出 | A | `tests/test_scoring_lifecycle.py`：`shutdown_scoring()`；正式段随退出清理 | 通过 |
| 30 | FastAPI 异常退出 | A | `tests/test_scoring_lifecycle.py`；supervisor ppid 看门狗用例 | 通过 |
| 31 | SQLite 与现场进程版本不一致 | A | `test_scoring_lifecycle.py`：构件哈希不一致只告警；`runtime_state` 以 SQLite 为准 | 通过 |
| 32 | FastAPI 重启恢复 | R | 重启后确认正式链重建、候选任务标 `INTERRUPTED`、无孤儿段 | 待执行 |
| 33 | 回滚成功 | A | `test_scoring_admin_commands.py` + `test_scoring_activation.py`：回滚任务创建与切换 | 通过 |
| 34 | 回滚目标验证失败 | R | 选一个构件缺失的历史 release，确认任务 FAILED 且正式版本不变 | 待执行 |
| 35 | 快速回滚通道 | A | `test_scoring_admin_commands.py`：`skip_observation=true` 记录事件；仍需健康检查 | 通过 |
| 36 | 完整升级→确认→运行→回滚 | R | 按 `scoring-cutover-runbook.md` 走一遍，记录每步耗时与 `activation_seq` | 待执行 |

## 5. 命名与清理

| # | 场景 | 类型 | 自动化证据 / 演练步骤 | 结论 |
| --- | --- | --- | --- | --- |
| 37 | 段命名 = 角色+任务；任务终态清理 | A | `tests/test_scoring_segment_manager.py`、`test_scoring_activation.py`：`delete_task_segments` / 消费者过位点后删除 | 通过 |
| 38 | 候选结果不写正式库 | A | `tests/test_scoring_candidate_metrics.py`：验证区无 `strategy_score` 写入 | 通过 |

## 6. 十条验收标准（逐条勾选）

| # | 标准 | 证据 | 结论 |
| --- | --- | --- | --- |
| 1 | 主服务持续运行并完成运行时版本切换 | 演练 #36 | 待执行 |
| 2 | 因子生产/数据写入不因候选验证停止 | 演练 #23（候选崩溃时正式段仍更新） | 待执行 |
| 3 | Runner 通过共享内存读取最新因子 | `test_scoring_factor_snapshot.py` | 通过（单测） |
| 4 | Runner 不加载因子 `.so` | `cargo` 只链 `qsg-signal-live`；Runner 仅读段 | 通过 |
| 5 | 候选结果不写正式结果 | #38 | 通过 |
| 6 | 步骤/日志/进程/段可按 `task_id` 追踪 | `task_logs`、`runtime_instances`、段名规则、`GET /admin/scoring/tasks/{id}`、`GET /admin/scoring/runtime` | 通过 |
| 7 | 重复管理请求不重复切换 | #27、#28 | 通过 |
| 8 | 失败/取消/重试/重启后状态收敛 | #20、#29~#32 | 部分（重启待演练） |
| 9 | 历史 release 完整验证后可回滚 | #33、#34 | 部分（失败路径待演练） |
| 10 | 真实 `limit_up.pyz` 按正式协议运行 | `QSG_REAL_PYZ=... pytest tests/test_scoring_real_pyz.py`：解压/探针/65 列预测通过；整链演练 #36 待执行 | 部分 |

## 7. 演练记录模板

```text
日期 / 环境 / 代码版本（三仓库 commit）：
执行人：
通过项：x/38
失败项 + issue 链接：
遗留风险：
下次演练前必须修复：
```

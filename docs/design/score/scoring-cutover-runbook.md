# 打分版本切换 · 双跑/灰度/部署/下线 Runbook（P6-01 ~ P6-04）

> 依据：`scoring-runtime-version-switch-design.md` §7~§12、任务清单 P6-01~P6-04。
> 本文只写**可执行步骤**；参数默认值以代码为准（`app/scoring/control_db.py`、`contracts.py`）。

## 0. 环境变量基线

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `QSG_SCORING_ENABLED` | `1` | 控制面总开关；`0` 时不做控制库初始化（开发/无 NAS 环境） |
| `QSG_SCORING_CONTROL_DB` | `/nas/qsg_monitor/state/scoring_control.db` | 控制库（SQLite，WAL） |
| `QSG_SCORING_RUNTIME_DIR` | `/nas/qsg_monitor/runtime` | releases / artifacts / logs / segments / audit |
| `QSG_SHM_DIR` | `/dev/shm` | 因子/分数共享内存段 |
| `QSG_SCORE_ENABLED` | `1` | 旧进程内打分开关；灰度期保持 `1`，下线时置 `0` |
| `QSG_SCORING_RUNTIME` | 空（按上一项推导） | `runner` / `in_process` 显式灰度开关，优先于 `QSG_SCORE_ENABLED` |
| `QSG_SUPERVISOR_TOKEN` | 无（启动时生成） | supervisor 内部令牌，只经环境变量传递，不落盘 |
| `QSG_SUPERVISOR_PORT` | `8765` | 只监听 `127.0.0.1` |
| `QSG_SCORING_MAX_UPLOAD_BYTES` | `209715200`（200MB） | 单文件上传上限 |
| `QSG_FACTOR_VALIDATOR_BIN` | 自动查找 | `qsg-factor-validate` 路径（repo `target/{debug,release}` → PATH） |

## 1. 首次部署（P6-03）

1. 建目录并授权（与 FastAPI 运行用户一致）：
   ```bash
   install -d -m 0750 /nas/qsg_monitor/state
   install -d -m 0750 /nas/qsg_monitor/runtime
   ```
2. 部署代码后，在 `service/` 内执行迁移与初始版本登记：
   ```bash
   .venv/bin/python -m app.scoring.init_release \
     --factors-dir /path/to/factors \
     --pyz /path/to/limit_up.pyz \
     --created-by ops
   ```
   - 首次会调用 `aliases.ensure_initial_aliases()` 幂等补齐 8 条文件名映射（不覆盖自定义）；
   - `.so` 经 `qsg-factor-validate` 校验；`.pyz` 在 `validate_score` 步骤校验；
   - `--dry-run` 只打印计划，不改库。
3. 启动方式（supervisor 必须是 FastAPI 的同父 launcher 子进程）：
   ```bash
   service/bin/qsg_scoring_launcher.sh
   ```
   等价于「生成 token → 后台 `python -m app.supervisor` → `exec uvicorn app.main:app`」。
   **不要**用 systemd 直接拉起 supervisor：它带有父进程看门狗，ppid 变成 1 会自退。
4. 健康检查：
   ```bash
   curl -s -H "Authorization: Bearer $TOKEN" localhost:8000/admin/scoring/state
   curl -s -H "Authorization: Bearer $QSG_SUPERVISOR_TOKEN" 127.0.0.1:8765/status
   ```
5. 重启/断电后：FastAPI 启动时 `startup_scoring()` 核对正式版本构件哈希；不一致只告警不阻断；
   候选任务由 `reap()` 标 `INTERRUPTED`，不自动续跑。
6. 日志：`runtime/logs/` 按进程分文件；`runtime/audit/audit-YYYY-MM-DD.jsonl` 保存无任务上下文的审计；
   建议 logrotate 按天切分、保留 30 天。

## 2. 双跑对照（P6-01）

目标：旧进程内打分与新 Runner **同时**产出，按 `(trade_date, ts_code)` 比较。

1. 保持 `QSG_SCORE_ENABLED=1`；确认新链路已激活：
   `GET /admin/scoring/state` 的 `actual_release_id` 非空且 `state=RUNNING`。
   双跑期间把候选 Runner 的 `strategy_id` 设为 `limit_up_runner`（默认 `limit_up`），
   两侧行才不会被 `strategy_score` 主键覆盖；正式切换后再改回 `limit_up`。

2. 日报字段（`service/scripts/scoring_dual_run_report.py`，见下）：
   - `compared`：两侧都有的 key 数；
   - `consistent`：`|score_new - score_old| <= 0.01` 且 `|seal_new - seal_old| <= 0.02`；
   - `missing_new` / `missing_old` / `diff`（附 release_id / 算法版本 / 交易日）。
3. 判定：一致率 `< 98%` 或 `missing_new > 1%` 触发告警，暂停灰度；
   差异必须能归因到 release（构件哈希）或算法版本，否则视为阻塞故障。

## 3. 灰度切换正式输出（P6-02）

灰度只改配置，不改代码：

| 阶段 | 新链路 | 旧链路 | 看板读取 | 回退动作 |
| --- | --- | --- | --- | --- |
| A 双跑 | 候选/正式段均有输出 | `QSG_SCORE_ENABLED=1` | 旧 | 停候选任务 |
| B 新链路写库 | `score_consumer` 写 `strategy_score` | `QSG_SCORE_ENABLED=1`（对照） | 新（`release_id` 非空） | 停 consumer，看板回退旧查询 |
| C 下线旧链路 | 唯一来源 | `QSG_SCORE_ENABLED=0` + 重启 | 新 | 恢复 `=1` 并重启（30 秒内） |

- B 阶段开始前跑 `POST /admin/scoring/commands/rollback` 演练一次目标版本回滚；
- C 阶段前执行 `app.scoring.cutover.precheck_cutover()`（或运维脚本）：
  `can_disable_legacy=true` 才允许改 env；
- 回退后必须能解释看板数据来源：`strategy_score.release_id/task_id/activation_seq` 三列可用于区分。

## 4. 旧实现下线（P6-04）

前置：P6-02 C 阶段稳定运行 ≥ 3 个交易日、双跑一致率达标。

1. 设置 `QSG_SCORE_ENABLED=0`，重启 FastAPI；
2. 确认无 `app.score.engine.ScoreEngine` 线程、无模型目录加载日志；
3. 灰度开关已落在 `signal_ingest.py`：`QSG_SCORING_RUNTIME=runner` 时即使
   `QSG_SCORE_ENABLED=1` 也不会构造 `ScoreEngine`、不加载模型（保留回退能力）。
   后续清理顺序：删除 `_enable_score_link()` 调用点 → `app/score/engine.py` 实时路径 →
   `algorithm`/模型加载（先删 engine 会破坏导入）；
4. 文档标注：`docs/adr/0003-limit-up-strategy-in-fastapi-process.md`、`docs/design/score/in-memory-score-no-compat-plan.md`
   顶部保留 `superseded by scoring-runtime-version-switch-design.md`；
5. 验收：`rg "ScoreEngine|_enable_score_link" service/app` 只剩历史注释。

> 当前仓库状态（2026-12-05）：**旧进程内打分实现已删除** —— `app/score/{engine,algorithm,features,repository,types}.py`、
> `app/score/limit_up/`、`app/score/model/`、`persist_strategy.py` 与 `_run_score` 全部移除；
> `cutover.legacy_enabled()` / `runtime_mode()` 保留为稳定接口，恒返回「旧链路关闭 / runner」。
> 本文 §1~§3 作为历史操作记录保留，§4「旧实现下线」的清理步骤已完成。

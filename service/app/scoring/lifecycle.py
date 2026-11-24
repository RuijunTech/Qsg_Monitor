"""FastAPI 生命周期接入（P3-10）——打分**控制面**的启动器。

这里管的是「版本发布/切换」，不是实时打分：

- 实时打分：MultiRunner（独立进程）→ 分数段 v2 → `scoring/multi_lifecycle.py` 的
  `MultiConsumerRuntime` 落 `model_score_latest`（开关 `QSG_MULTI_SCORE_ENABLED`）。
- 本模块：上传/校验/构建 release/候选/切替的 12 步任务控制面（`/admin/scoring`）。

FastAPI 进程**不**启动因子/Runner 进程，也不 import 打分算法包；启动时只做：

1. 初始化控制库（建表/补 `runtime_state` 单例）；
2. 读取现役状态并校验正式版本构件哈希（启动期快速失败，避免带病运行）；
3. 把上次进程退出时未结束的任务标 `INTERRUPTED`；
4. 记录审计事件（无任务事件走 `runtime/audit/`）；
5. 启动 12 步任务执行器；
6. 仅当 `QSG_SCORING_LEGACY=1` 时，额外拉起旧分数消费者并重建正式链（D2 起休眠）。

失败语义：任何失败都只记 WARNING/ERROR 进返回值，不抛异常、不阻断后端其他功能
（看板/回放仍需可用）。唯一提前返回的情况是控制库初始化失败。

控制面路径：
- `QSG_SCORING_CONTROL_DB`（默认 `/nas/qsg_monitor/state/scoring_control.db`）控制库；
- `QSG_SCORING_RUNTIME_DIR`（默认 `/nas/qsg_monitor/runtime`）放 staging/releases。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from . import audit, consumer_runtime, control_db, runtime_state, task_runner, workflow

logger = logging.getLogger(__name__)

# 后台组件句柄：进程级单例，startup 幂等、shutdown 统一回收。
# TaskRunner / 旧消费者各自在别的线程里跑，故各自持有一条独立 SQLite 连接
#（不能复用 startup 期间主线程那条连接）。
_task_runner: Optional["task_runner.TaskRunner"] = None
_runner_conn: Optional[sqlite3.Connection] = None
_consumer: Optional["consumer_runtime.ConsumerRuntime"] = None
_consumer_conn: Optional[sqlite3.Connection] = None


@dataclass
class ScoringStartup:
    """一次启动检查的结果（由调用方 `main.lifespan` 负责打日志）。

    - `enabled=False`：被 `QSG_SCORING_ENABLED` 整体关闭，后续字段无意义；
    - `db_path`：控制库实际路径（init 成功才有）；
    - `release_id`：`runtime_state.actual_release_id`（现役正式版本，可能为空）；
    - `warnings`：可继续运行的异常（任务中断、正式链重建失败、段布局升级等）；
    - `errors`：控制面检查/初始化失败；仍不抛异常，后端照常提供看板/回放。
    """

    enabled: bool
    db_path: Optional[str] = None
    release_id: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def scoring_enabled() -> bool:
    """控制面总开关 `QSG_SCORING_ENABLED`（默认开）。

    注意：只关控制面（上传/任务/版本切换），不影响 MultiRunner 出分，也不影响
    看板读 `model_score_latest`。识别为关闭的取值：`0`/`false`/`False`/空串。
    """
    return os.getenv("QSG_SCORING_ENABLED", "1") not in {"0", "false", "False", ""}


def startup_scoring() -> ScoringStartup:
    """初始化控制面；异常不外抛（返回结果里带 errors）。

    执行顺序（除步骤 1、2 外，每步失败只记录、不中断后续步骤）：

    1. `QSG_SCORING_ENABLED` 总开关；关闭则直接返回 `enabled=False`。
    2. `init_control_db()`：建目录 + 应用 migrations + 补 `runtime_state` 单例行。
       这是唯一会提前 return 的失败点（没有控制库，后面都无从谈起）。
    3. `get_runtime_state()`：读现役 release / 候选指针 / 活跃段 / `activation_seq`。
    4. `_verify_active_release()`：现役 release 的 factor/score manifest 与文件哈希校验。
    5. `_recover_interrupted_tasks()`：非终态任务标 `INTERRUPTED`，清候选指针。
    6. 审计 `scoring.startup`，然后启动后台组件：
       - `_start_task_runner()`（默认开，`QSG_SCORING_TASK_RUNNER`）；
       - `QSG_SCORING_LEGACY=1` 时才走 `_start_consumer()` + `_autostart_main_chain()`，
         后者还依赖 `QSG_SUPERVISOR_URL` / `QSG_SCORING_AUTOSTART_MAIN`。

    副作用提醒：**任务执行器在步骤 3-5 检查失败后仍会启动**——它在 try/except
    之外，只有步骤 2 失败会提前返回。这样校验告警不会挡住后续人工修复任务。
    """
    # 1. 总开关：关闭时连控制库都不创建（测试与紧急停用都依赖这一点）。
    if not scoring_enabled():
        logger.info("scoring: QSG_SCORING_ENABLED 关闭，跳过控制面初始化")
        return ScoringStartup(enabled=False)

    result = ScoringStartup(enabled=True)
    # 2. 控制库：建目录/跑 migrations/补单例行。失败是唯一会提前返回的路径。
    try:
        db_path = control_db.init_control_db()
        result.db_path = str(db_path)
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"控制库初始化失败：{exc}")
        logger.error("scoring: 控制库初始化失败：%s", exc)
        return result

    # 3-5. 只读状态 + 校验现役 release + 恢复中断任务；统一用一条连接，结束即关。
    #      这段任何异常都只进 errors，保证后端仍能起（看板/回放不依赖控制面）。
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = control_db.connect(db_path)
        # 3. 现役状态：release_id / candidate / active_task / 段名 / activation_seq。
        state = runtime_state.get_runtime_state(conn)
        result.release_id = state.actual_release_id
        # 4. 有现役版本才校验构件；缺失/哈希不符只记 errors（不自动回滚）。
        if state.actual_release_id:
            _verify_active_release(conn, state.actual_release_id, result)
        # 5. 上次进程退出时没跑完的任务，统一收口成 INTERRUPTED。
        _recover_interrupted_tasks(conn, result)
        audit.record_event(
            conn,
            action="scoring.startup",
            actor="system",
            message="控制面初始化完成",
            details={
                "release_id": state.actual_release_id,
                "activation_seq": state.activation_seq,
            },
        )
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"控制面检查失败：{exc}")
        logger.error("scoring: 控制面检查失败：%s", exc)
    finally:
        if conn is not None:
            conn.close()
    # 6a. 任务执行器：常驻线程推进 12 步；不直接起子进程（走 supervisor HTTP）。
    #     注意它在上面 try/except 之外 —— 校验失败也照常启动，便于人工修复后继续推进。
    _start_task_runner(db_path, result)
    # 6b. D2（multi-model 切换）：旧消费者与正式链自动重建不再启动（代码休眠）。
    #     `QSG_SCORING_LEGACY` 是这一整块的总闸；不设时下面两个 helper 里的
    #     QSG_SCORING_CONSUMER / QSG_SCORING_AUTOSTART_MAIN 写了也不生效。
    #     需临时诊断旧链路时设 QSG_SCORING_LEGACY=1。
    if os.getenv("QSG_SCORING_LEGACY", "") not in {"", "0", "false", "False"}:
        _start_consumer(db_path, result)
        _autostart_main_chain(result)
    else:
        logger.info("scoring: 旧打分链路已休眠（multi-model Runner 接管）；"
                    "诊断需临时启用时设 QSG_SCORING_LEGACY=1")
    return result


def _autostart_main_chain(result: ScoringStartup) -> None:
    """有正式 release 且配置了 supervisor 时，重建正式链（P3-10 恢复）。

    仅在 `QSG_SCORING_LEGACY=1` 时被调用。前置条件（任一不满足就跳过/记 warning）：

    - `result.release_id` 非空（步骤 3 读到的现役版本）；
    - `QSG_SUPERVISOR_URL` 已配置；
    - `QSG_SCORING_AUTOSTART_MAIN` 未显式关闭（默认 `1`）；
    - `runtime_state` 里有正式 factor/score 段名。

    重建参数：交易日 `QSG_SCORING_TRADE_DATE`（默认今天，Asia/Shanghai）、
    MDBX 根 `QUOTE_MDBX_ROOT`、令牌 `QSG_SUPERVISOR_TOKEN`、
    strategy `QSG_SCORING_STRATEGY_ID`（默认 `limit_up_runner`）。

    副作用：supervisor 在 prepare 阶段可能把旧布局分数段升级成槽位布局，此时会把
    `runtime_state.active_score_segment` 同步到实际在写的段（并记一条 warning）。
    """
    if not result.release_id:
        return
    url = os.getenv("QSG_SUPERVISOR_URL")
    if not url:
        logger.info("scoring: 未配置 QSG_SUPERVISOR_URL，跳过正式链重建")
        return
    if os.getenv("QSG_SCORING_AUTOSTART_MAIN", "1") in {"0", "false", "False", ""}:
        return
    conn = None
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from ..supervisor.client import SupervisorClient

        conn = control_db.connect()
        state = runtime_state.get_runtime_state(conn)
        if not state.active_factor_segment or not state.active_score_segment:
            result.warnings.append("正式链重建跳过：缺少正式段名")
            return
        date = os.getenv("QSG_SCORING_TRADE_DATE") or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).strftime("%Y%m%d")
        client = SupervisorClient(url)
        started = client.start_chain(
            {
                "task_id": state.active_task_id or f"main-{date}",
                "role": "main",
                "release_id": state.actual_release_id,
                "date": date,
                "factor_segment": state.active_factor_segment,
                "score_segment": state.active_score_segment,
                "db_root": os.getenv("QUOTE_MDBX_ROOT", "/srv/quote/data"),
                "supervisor_token": os.getenv("QSG_SUPERVISOR_TOKEN", ""),
                "strategy_id": os.getenv("QSG_SCORING_STRATEGY_ID", "limit_up_runner"),
            }
        )
        # supervisor 在 prepare 阶段可能把旧布局（追加帧）的分数段升级成槽位布局的
        # 下一段；指针以 runtime_state 为准，这里把它同步到实际在写的段。
        score_segment = str((started or {}).get("score_segment") or "")
        if score_segment and score_segment != state.active_score_segment:
            runtime_state.update_state(conn, active_score_segment=score_segment)
            result.warnings.append(
                f"分数段布局升级：{state.active_score_segment} → {score_segment}"
            )
            logger.warning(
                "scoring: 分数段布局升级，正式段指针 %s → %s",
                state.active_score_segment,
                score_segment,
            )
        logger.info("scoring: 正式链已按 %s 重建", state.actual_release_id)
    except Exception as exc:  # noqa: BLE001
        result.warnings.append(f"正式链重建失败：{exc}")
        logger.warning("scoring: 正式链重建失败：%s", exc)
    finally:
        if conn is not None:
            conn.close()


def _recover_interrupted_tasks(conn: sqlite3.Connection, result: ScoringStartup) -> None:
    """进程重启时把未结束任务标 INTERRUPTED（P3-10 启动恢复）。

    判据：`workflow_tasks.status` 不在 `TERMINAL_TASK_STATUSES` 里（即进程退出时
    停在 CREATED…SWITCHING 任一阶段）。每条任务：

    1. 迁移到 `INTERRUPTED`（`current_step=None`，保留历史步骤供前端展示）；
    2. `clear_candidate()` 清掉候选指针，并把 `desired_release_id` 回落为现役版本；
    3. `restore_active_task_id()` 把 `active_task_id` 还原为现役 release 的归属任务。

    当前实现按任务逐条处理（单活跃任务约束下通常至多一条）；若将来放开并发，
    逐条收口仍然成立。恢复失败只记 errors，不影响后续启动。
    """
    rows = conn.execute(
        "SELECT task_id, status FROM workflow_tasks WHERE status NOT IN ({})".format(
            ",".join("?" * len(workflow.TERMINAL_TASK_STATUSES))
        ),
        tuple(workflow.TERMINAL_TASK_STATUSES),
    ).fetchall()
    for row in rows:
        try:
            workflow.transition(
                conn, row["task_id"], workflow.INTERRUPTED, current_step=None
            )
            runtime_state.clear_candidate(conn)
            runtime_state.restore_active_task_id(conn)
            result.warnings.append(
                f"任务 {row['task_id']} 在 {row['status']} 状态中断，已标记 INTERRUPTED"
            )
            logger.warning(
                "scoring: 任务 %s（%s）启动时标记 INTERRUPTED",
                row["task_id"],
                row["status"],
            )
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"任务 {row['task_id']} 中断标记失败：{exc}")
            logger.error("scoring: 任务 %s 中断标记失败：%s", row["task_id"], exc)


def _start_task_runner(db_path, result: ScoringStartup) -> None:
    """启动 12 步任务执行器（常驻线程，单实例）。

    开关：`QSG_SCORING_TASK_RUNNER`（默认开）、轮询 `QSG_SCORING_TASK_POLL`（默认 1.0s）。
    执行器只做控制面编排：步骤 handler 通过 supervisor HTTP 起候选/重建链，
    不 import 打分实现，也不在 FastAPI 进程内跑模型。
    """
    global _task_runner, _runner_conn
    if os.getenv("QSG_SCORING_TASK_RUNNER", "1") in {"0", "false", "False", ""}:
        logger.info("scoring: QSG_SCORING_TASK_RUNNER 关闭，任务执行器不启动")
        return
    if _task_runner is not None:
        return
    try:
        _runner_conn = control_db.connect(db_path)
        _task_runner = task_runner.TaskRunner(
            _runner_conn,
            poll_interval=float(os.getenv("QSG_SCORING_TASK_POLL", "1.0")),
        )
        _task_runner.start()
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"任务执行器启动失败：{exc}")
        logger.error("scoring: 任务执行器启动失败：%s", exc)


def _start_consumer(db_path, result: ScoringStartup) -> None:
    """启动旧分数消费者（读旧分数段 → `strategy_score`）。

    仅在 `QSG_SCORING_LEGACY=1` 时被调用（D2 后默认休眠）。
    开关：`QSG_SCORING_CONSUMER`（默认开）、轮询 `QSG_SCORING_CONSUMER_POLL`（默认 1.0s）、
    落库 `IMMUTABLE_DB`、策略 `QSG_SCORING_STRATEGY_ID`（默认 `limit_up_runner`）。
    """
    global _consumer, _consumer_conn
    if os.getenv("QSG_SCORING_CONSUMER", "1") in {"0", "false", "False", ""}:
        logger.info("scoring: QSG_SCORING_CONSUMER 关闭，正式分数消费者不启动")
        return
    if _consumer is not None:
        return
    try:
        _consumer_conn = control_db.connect(db_path)
        _consumer = consumer_runtime.ConsumerRuntime(
            _consumer_conn,
            os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"),
            strategy_id=os.getenv("QSG_SCORING_STRATEGY_ID", "limit_up_runner"),
            poll_interval=float(os.getenv("QSG_SCORING_CONSUMER_POLL", "1.0")),
        )
        consumer_runtime.set_runtime(_consumer)
        _consumer.start()
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"分数消费者启动失败：{exc}")
        logger.error("scoring: 分数消费者启动失败：%s", exc)


def _verify_active_release(
    conn: sqlite3.Connection, release_id: str, result: ScoringStartup
) -> None:
    """校验现役 release 的构件完整性（启动期快速失败）。

    流程：`releases` 行 → factor/score 两个 manifest（`<runtime_dir>/releases/...`）
    → `release_builder.verify_release_files()` 逐文件核对哈希。

    失败只写 `result.errors`（`main.py` 会打 ERROR），不自动回滚、不改 runtime_state；
    此时系统处于「带病运行」状态，应人工用 `/admin/scoring/commands/rollback` 处理。
    """
    from . import layout, release_builder, releases

    row = conn.execute(
        "SELECT * FROM releases WHERE release_id = ?", (release_id,)
    ).fetchone()
    if row is None:
        result.errors.append(f"正式版本未登记：{release_id}")
        return
    try:
        factor_path = (
            layout.release_dir("factor", row["factor_release_id"])
            / releases.FACTOR_MANIFEST_FILENAME
        )
        score_path = (
            layout.release_dir("score", row["score_release_id"])
            / releases.SCORE_MANIFEST_FILENAME
        )
        _release, factor_manifest, score_manifest = releases.load_release_bundle(
            factor_path, score_path, row["manifest_path"]
        )
        errors = release_builder.verify_release_files(factor_manifest, score_manifest)
        if errors:
            result.errors.append("；".join(errors))
            logger.error("scoring: 正式版本构件校验失败：%s", errors)
            return
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"正式版本构件校验失败：{exc}")
        logger.error("scoring: 正式版本构件校验失败：%s", exc)
        return
    logger.info("scoring: 正式版本 %s 构件校验通过", release_id)


def shutdown_scoring() -> None:
    """停止后台组件并关闭连接（在 `main.lifespan` 的 yield 之后调用）。

    顺序：先停消费者（避免停库后还在写）→ 再停任务执行器 → 最后关连接。
    每步都判空，因此重复调用（reload/测试）是安全的。
    """
    global _task_runner, _runner_conn, _consumer, _consumer_conn
    if _consumer is not None:
        _consumer.stop()
        consumer_runtime.set_runtime(None)
        _consumer = None
    if _consumer_conn is not None:
        _consumer_conn.close()
        _consumer_conn = None
    if _task_runner is not None:
        _task_runner.stop()
        _task_runner = None
    if _runner_conn is not None:
        _runner_conn.close()
        _runner_conn = None
    logger.info("scoring: 控制面关闭")

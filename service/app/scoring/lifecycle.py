"""FastAPI 生命周期接入（P3-10）。

FastAPI 进程**不**启动因子/Runner 进程，也不 import 打分算法包；这里只做：

1. 初始化控制库（建表/补 `runtime_state` 单例）；
2. 校验当前正式版本的构件哈希（启动期快速失败，避免带病运行）；
3. 记录审计事件（无任务事件走 `runtime/audit/`）。

任何失败都只记 WARNING/ERROR，不阻断后端其他功能（看板/回放仍需可用）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from . import audit, consumer_runtime, control_db, runtime_state, task_runner, workflow

logger = logging.getLogger(__name__)

_task_runner: Optional["task_runner.TaskRunner"] = None
_runner_conn: Optional[sqlite3.Connection] = None
_consumer: Optional["consumer_runtime.ConsumerRuntime"] = None
_consumer_conn: Optional[sqlite3.Connection] = None


@dataclass
class ScoringStartup:
    enabled: bool
    db_path: Optional[str] = None
    release_id: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def scoring_enabled() -> bool:
    return os.getenv("QSG_SCORING_ENABLED", "1") not in {"0", "false", "False", ""}


def startup_scoring() -> ScoringStartup:
    """初始化控制面；异常不外抛（返回结果里带 errors）。"""
    if not scoring_enabled():
        logger.info("scoring: QSG_SCORING_ENABLED 关闭，跳过控制面初始化")
        return ScoringStartup(enabled=False)

    result = ScoringStartup(enabled=True)
    try:
        db_path = control_db.init_control_db()
        result.db_path = str(db_path)
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"控制库初始化失败：{exc}")
        logger.error("scoring: 控制库初始化失败：%s", exc)
        return result

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = control_db.connect(db_path)
        state = runtime_state.get_runtime_state(conn)
        result.release_id = state.actual_release_id
        if state.actual_release_id:
            _verify_active_release(conn, state.actual_release_id, result)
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
    _start_task_runner(db_path, result)
    # D2（multi-model 切换）：旧消费者与正式链自动重建不再启动（代码休眠）。
    # 需临时诊断旧链路时设 QSG_SCORING_LEGACY=1。
    if os.getenv("QSG_SCORING_LEGACY", "") not in {"", "0", "false", "False"}:
        _start_consumer(db_path, result)
        _autostart_main_chain(result)
    else:
        logger.info("scoring: 旧打分链路已休眠（multi-model Runner 接管）；"
                    "诊断需临时启用时设 QSG_SCORING_LEGACY=1")
    return result


def _autostart_main_chain(result: ScoringStartup) -> None:
    """有正式 release 且配置了 supervisor 时，重建正式链（P3-10 恢复）。"""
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
    """进程重启时把未结束任务标 INTERRUPTED（P3-10 启动恢复）。"""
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
    """停止任务执行器/消费者并关闭连接。"""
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

"""任务命令（P5-02）：结束观察、确认、取消、重试、回滚。

命令层只做**幂等语义与审计**，状态迁移交给 `workflow`，切换交给
`activation`（P4-06）。所有命令都记录 `audit.*`：
operator / operation / result / request_time（P5-03）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from . import activation, audit, consumer_runtime, runtime_state, supervisor_ops, tasks, workflow

SKIP_OBSERVATION_EVENT = "task.skip_observation"


class CommandNotFound(LookupError):
    """任务不存在。"""


class CommandConflict(RuntimeError):
    """状态不允许该命令（409）。"""


class CommandInvalid(ValueError):
    """参数非法（422）。"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _audit(
    conn: sqlite3.Connection,
    *,
    action: str,
    actor: str,
    task_id: str,
    result: str,
    operation: Optional[str] = None,
    request_time: Optional[str] = None,
    **details,
) -> None:
    audit.record_event(
        conn,
        action=action,
        actor=actor,
        task_id=task_id,
        message=f"{action} → {result}",
        details={
            "operation": operation or action,
            "result": result,
            "request_time": request_time or _now(),
            **details,
        },
    )


def _task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    try:
        return workflow.get_task(conn, task_id)
    except workflow.TaskNotFound as exc:
        raise CommandNotFound(task_id) from exc


def finish_observation(
    conn: sqlite3.Connection, *, task_id: str, actor: str, request_time: Optional[str] = None
) -> dict:
    task = _task(conn, task_id)
    try:
        status = workflow.request_finish_observation(conn, task_id)
    except workflow.WorkflowError as exc:
        raise CommandConflict(str(exc)) from exc
    _audit(
        conn,
        action="task.finish_observation",
        actor=actor,
        task_id=task_id,
        result=status,
        operation=task["operation"],
        request_time=request_time,
    )
    return {"task_id": task_id, "status": status}


def confirm(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    actor: str,
    consumer=None,
    request_time: Optional[str] = None,
) -> dict:
    task = _task(conn, task_id)
    try:
        result = activation.activate_release(
            conn, task_id=task_id, actor=actor, consumer=consumer
        )
    except (activation.ActivationError, runtime_state.RuntimeStateError) as exc:
        raise CommandConflict(str(exc)) from exc
    except workflow.WorkflowError as exc:
        raise CommandConflict(str(exc)) from exc
    # 旧正式链已由 activate_release() 在转正前停掉；转正后的 main 链要留着跑。
    if consumer is None:
        consumer_runtime.notify_activation(
            score_segment=result.score_segment,
            release_id=result.release_id,
            task_id=task_id,
            activation_seq=result.activation_seq,
        )
    # §7.5 真实清理（不再由 mark_succeeded 假标）：删掉不再被指针引用的旧正式段
    cleanup = activation.run_cleanup_step(conn, task_id=task_id, actor=actor)
    _audit(
        conn,
        action="task.confirm",
        actor=actor,
        task_id=task_id,
        result="activated",
        operation=task["operation"],
        request_time=request_time,
        release_id=result.release_id,
        activation_seq=result.activation_seq,
    )
    return {
        "task_id": task_id,
        "status": workflow.SUCCEEDED,
        **result.as_dict(),
        "cleanup": cleanup,
    }


def cancel(
    conn: sqlite3.Connection, *, task_id: str, actor: str, request_time: Optional[str] = None
) -> dict:
    task = _task(conn, task_id)
    try:
        status = workflow.request_cancel(conn, task_id)
    except workflow.WorkflowError as exc:
        raise CommandConflict(str(exc)) from exc
    purged: list[str] = []
    if not status.startswith("already_"):
        # 先停链再改指针：停之前段还在被写，删了会丢帧
        purged = supervisor_ops.discard_candidate(task_id)
        runtime_state.clear_candidate(conn, keep_active_task=True)
        runtime_state.restore_active_task_id(conn)
    _audit(
        conn,
        action="task.cancel",
        actor=actor,
        task_id=task_id,
        result=status,
        operation=task["operation"],
        request_time=request_time,
    )
    return {"task_id": task_id, "status": status, "purged": purged}


def retry(
    conn: sqlite3.Connection, *, task_id: str, actor: str, request_time: Optional[str] = None
) -> dict:
    task = _task(conn, task_id)
    try:
        result = workflow.request_retry(conn, task_id)
    except workflow.StepAttemptsExhausted as exc:
        raise CommandConflict(str(exc)) from exc
    except workflow.WorkflowError as exc:
        raise CommandConflict(str(exc)) from exc
    _audit(
        conn,
        action="task.retry",
        actor=actor,
        task_id=task_id,
        result=result["status"],
        operation=task["operation"],
        request_time=request_time,
        resume_step=result.get("resume_step"),
    )
    return {"task_id": task_id, **result}


def rollback(
    conn: sqlite3.Connection,
    *,
    actor: str,
    target_release_id: str,
    skip_observation: bool = False,
    request_time: Optional[str] = None,
) -> dict:
    try:
        created = tasks.create_rollback_task(
            conn, operator_id=actor, target_release_id=target_release_id
        )
    except tasks.TaskRequestError as exc:
        raise CommandInvalid(str(exc)) from exc
    except workflow.ConcurrentTaskError as exc:
        raise CommandConflict(str(exc)) from exc
    if skip_observation:
        workflow.append_log(
            conn,
            created.task_id,
            level="INFO",
            event_type=SKIP_OBSERVATION_EVENT,
            message="快速回滚：跳过观察窗口（仍需健康检查）",
        )
    _audit(
        conn,
        action="task.rollback",
        actor=actor,
        task_id=created.task_id,
        result="created",
        operation="rollback",
        request_time=request_time,
        target_release_id=target_release_id,
        skip_observation=skip_observation,
    )
    return {
        "task_id": created.task_id,
        "operation": created.operation,
        "status": workflow.CREATED,
        "base_release_id": created.base_release_id,
        "target_release_id": created.target_release_id,
        "skip_observation": skip_observation,
    }


def skip_observation_requested(conn: sqlite3.Connection, task_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM task_logs WHERE task_id = ? AND event_type = ? LIMIT 1",
        (task_id, SKIP_OBSERVATION_EVENT),
    ).fetchone()
    return row is not None

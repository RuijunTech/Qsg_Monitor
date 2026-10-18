"""步骤执行器：顺序跑 12 步、瞬时故障重试、永久故障立即失败（设计 §7）。

与状态机的分工：

- :mod:`workflow` 负责"状态/步骤/尝试次数"的落库；
- 本模块负责"怎么跑 handler、失败后要不要重试、sleep 多久"。

重试策略（§7.2）：同一 `task_id`/步骤内累加 `attempt_no`，最多 3 次，
退避 1/5/15 秒；只有**临时故障**（超时、连接不上 supervisor、心跳丢失、
进程启动竞态）重试，契约/哈希/ABI/权限类错误直接失败。

`run_task` 不依赖 FastAPI/supervisor，测试注入 `sleep` 与假 handler 即可。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from . import workflow

logger = logging.getLogger(__name__)

BACKOFF_SECONDS: tuple[float, ...] = (1.0, 5.0, 15.0)

#: 可重试的错误码（由 handler 抛 `StepFailure(code=...)` 指定）。
TRANSIENT_CODES: frozenset[str] = frozenset(
    {
        "timeout",
        "connection_error",
        "supervisor_unavailable",
        "heartbeat_lost",
        "process_not_ready",
        "temporarily_unavailable",
        "segment_busy",
    }
)


class StepFailure(RuntimeError):
    """handler 报错：`transient=False` 时立即失败，不消耗重试次数。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "step_failed",
        transient: Optional[bool] = None,
        details: Optional[dict] = None,
    ) -> None:
        self.code = code
        self.transient = (
            code in TRANSIENT_CODES if transient is None else bool(transient)
        )
        self.details = details or {}
        super().__init__(message)


class StepCancelled(RuntimeError):
    """任务在执行中被取消（边界检查点发现状态已终态）。"""


@dataclass
class StepContext:
    """handler 拿到的只读上下文 + 记录出口。"""

    conn: object
    task_id: str
    step_name: str
    attempt_no: int
    workdir: Optional[object] = None
    options: dict = field(default_factory=dict)

    def log(self, message: str, *, level: str = "INFO", **details) -> None:
        workflow.append_log(
            self.conn,
            self.task_id,
            level=level,
            event_type=f"{self.step_name}:{level.lower()}",
            message=message,
            step_name=self.step_name,
            details=details or None,
        )


StepHandler = Callable[[StepContext], Optional[dict]]


@dataclass
class StepOutcome:
    step_name: str
    status: str  # SUCCEEDED | SKIPPED | FAILED
    attempts: int = 0
    error: Optional[str] = None


@dataclass
class TaskRunResult:
    task_id: str
    status: str
    steps: list[StepOutcome] = field(default_factory=list)

    @property
    def failed_step(self) -> Optional[str]:
        for outcome in self.steps:
            if outcome.status == workflow.STEP_FAILED:
                return outcome.step_name
        return None


def _purge_failed_runtime(conn, task_id: str) -> None:
    """永久失败收口（§6.5）：停候选链 + 删段 + 清候选指针。

    不清理就会留下持续写段的孤儿链（80% 切段下 ~0.9GB/h）和无法释放的
    共享内存；清理失败只告警，不能反向把任务状态与日志搞坏。
    """
    purged: list[str] = []
    try:
        from . import supervisor_ops

        purged = supervisor_ops.discard_candidate(task_id)
    except Exception:  # noqa: BLE001
        logger.exception("评分任务 %s：停止候选链失败", task_id)
    try:
        from . import runtime_state

        runtime_state.clear_candidate(conn, keep_active_task=True)
        runtime_state.restore_active_task_id(conn)
    except Exception:  # noqa: BLE001
        logger.exception("评分任务 %s：清空候选指针失败", task_id)
    try:
        workflow.append_log(
            conn,
            task_id,
            level="INFO",
            event_type="runtime_purged",
            message=f"已停止候选链并清理运行段（回收 {len(purged)} 个）",
            details={"purged": purged},
        )
    except Exception:  # noqa: BLE001
        logger.exception("评分任务 %s：写清理日志失败", task_id)


def _fail_task(conn, task_id: str, *, error: str) -> None:
    """标记失败 + 回收候选运行态（唯一的失败出口）。"""
    workflow.fail_task(conn, task_id, step_name=None, error=error)
    _purge_failed_runtime(conn, task_id)


def _is_cancelled(conn, task_id: str) -> bool:
    task = workflow.get_task(conn, task_id)
    return task["status"] in (
        workflow.CANCELLED,
        workflow.INTERRUPTED,
        workflow.ROLLED_BACK,
    )


def _ensure_entry_status(conn, task_id: str, step_name: str) -> None:
    """把任务推进到该步骤所属阶段（允许从 FAILED 重试恢复）。"""
    target = workflow.STEP_ENTRY_STATUS[step_name]
    task = workflow.get_task(conn, task_id)
    current = task["status"]
    if current in workflow.TERMINAL_TASK_STATUSES:
        raise StepCancelled(f"任务已结束（{current}），不再执行 {step_name}")
    if current == target:
        return
    if current in (workflow.FAILED, workflow.CREATED):
        workflow.transition(conn, task_id, target, current_step=step_name, force=True)
        return
    if target in workflow.TASK_TRANSITIONS.get(current, frozenset()):
        workflow.transition(conn, task_id, target, current_step=step_name)
        return
    raise workflow.InvalidTransition(task_id, current, target)


def run_step(
    conn,
    task_id: str,
    step_name: str,
    handler: StepHandler,
    *,
    ctx_options: Optional[dict] = None,
    sleep: Callable[[float], None] = time.sleep,
    backoff: tuple[float, ...] = BACKOFF_SECONDS,
) -> StepOutcome:
    """跑单个步骤（含重试），返回结果；失败已在库里标记。"""
    step = next(
        (s for s in workflow.get_steps(conn, task_id) if s["step_name"] == step_name),
        None,
    )
    if step is None:
        raise workflow.WorkflowError(f"任务 {task_id} 没有步骤 {step_name}")
    if step["status"] == workflow.SKIPPED:
        return StepOutcome(step_name=step_name, status=workflow.SKIPPED, attempts=0)

    _ensure_entry_status(conn, task_id, step_name)

    last_error: Optional[str] = None
    while True:
        if _is_cancelled(conn, task_id):
            raise StepCancelled(step_name)

        workflow.start_step(conn, task_id, step_name)
        attempt_no = conn.execute(
            "SELECT attempt_count FROM workflow_steps WHERE task_id = ? AND step_name = ?",
            (task_id, step_name),
        ).fetchone()["attempt_count"]
        ctx = StepContext(
            conn=conn,
            task_id=task_id,
            step_name=step_name,
            attempt_no=attempt_no,
            options=dict(ctx_options or {}),
        )
        try:
            result = handler(ctx) or {}
            workflow.finish_step(
                conn, task_id, step_name, workflow.STEP_SUCCEEDED, result=result
            )
            return StepOutcome(step_name=step_name, status=workflow.STEP_SUCCEEDED, attempts=attempt_no)
        except StepFailure as exc:
            last_error = str(exc)
            workflow.finish_step(
                conn,
                task_id,
                step_name,
                workflow.STEP_FAILED,
                error=last_error,
                result={"code": exc.code, "details": exc.details},
            )
            if not exc.transient:
                if _is_cancelled(conn, task_id):
                    raise StepCancelled(step_name) from exc
                _fail_task(conn, task_id, error=f"{step_name}: {last_error}")
                return StepOutcome(
                    step_name=step_name,
                    status=workflow.STEP_FAILED,
                    attempts=attempt_no,
                    error=last_error,
                )
            if attempt_no >= workflow.MAX_STEP_ATTEMPTS:
                if _is_cancelled(conn, task_id):
                    raise StepCancelled(step_name) from exc
                _fail_task(
                    conn,
                    task_id,
                    error=f"{step_name}: 重试 {attempt_no} 次仍失败：{last_error}",
                )
                return StepOutcome(
                    step_name=step_name,
                    status=workflow.STEP_FAILED,
                    attempts=attempt_no,
                    error=last_error,
                )
            delay = backoff[min(attempt_no - 1, len(backoff) - 1)]
            ctx.log(
                f"临时故障，{delay}s 后重试（第 {attempt_no + 1} 次）：{last_error}",
                level="WARN",
                code=exc.code,
            )
            sleep(delay)
        except StepCancelled:
            raise
        except Exception as exc:  # handler 自身 bug：按永久故障收口，避免任务卡住
            last_error = f"{type(exc).__name__}: {exc}"
            workflow.finish_step(
                conn,
                task_id,
                step_name,
                workflow.STEP_FAILED,
                error=last_error,
            )
            _fail_task(conn, task_id, error=f"{step_name}: {last_error}")
            return StepOutcome(
                step_name=step_name,
                status=workflow.STEP_FAILED,
                attempts=attempt_no,
                error=last_error,
            )


def run_task(
    conn,
    task_id: str,
    handlers: Mapping[str, StepHandler],
    *,
    ctx_options: Optional[dict] = None,
    sleep: Callable[[float], None] = time.sleep,
    stop_after: Optional[str] = None,
) -> TaskRunResult:
    """按顺序执行任务剩余步骤；`stop_after` 命中后停止（用于分阶段推进）。

    handler 缺失的步骤按 `SKIPPED` 处理并写日志，便于阶段二/三逐步接入。
    """
    outcomes: list[StepOutcome] = []
    for step_name in workflow.STEP_NAMES:
        if _is_cancelled(conn, task_id):
            raise StepCancelled(step_name)

        step = next(
            s for s in workflow.get_steps(conn, task_id) if s["step_name"] == step_name
        )
        if step["status"] in (workflow.STEP_SUCCEEDED, workflow.SKIPPED):
            outcomes.append(
                StepOutcome(
                    step_name=step_name,
                    status=step["status"],
                    attempts=step["attempt_count"],
                )
            )
            continue

        handler = handlers.get(step_name)
        if handler is None:
            workflow.append_log(
                conn,
                task_id,
                level="INFO",
                event_type="step_paused",
                message="该步骤尚未接入执行器，任务停在此处",
                step_name=step_name,
            )
            break

        outcome = run_step(
            conn,
            task_id,
            step_name,
            handler,
            ctx_options=ctx_options,
            sleep=sleep,
        )
        outcomes.append(outcome)
        if outcome.status == workflow.STEP_FAILED:
            break
        if stop_after is not None and step_name == stop_after:
            break

    return TaskRunResult(
        task_id=task_id,
        status=workflow.get_task(conn, task_id)["status"],
        steps=outcomes,
    )

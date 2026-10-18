"""任务状态机、12 个固定步骤、重试与幂等命令（设计 §6、§7、§9）。

设计要点：

- 状态集合固定，非法迁移抛 :class:`InvalidTransition`；
- 只允许一个活动任务（非终态），由 `BEGIN IMMEDIATE` 串行化保证；
- 12 个步骤顺序固定，未涉及的组件标 `SKIPPED`（步骤仍占位，便于前端展示全流程）；
- 重试不改 `task_id`，在 `workflow_step_attempts` 上累加 `attempt_no`（最多 3 次），
  重试从第一个非 `SUCCEEDED`/`SKIPPED` 的步骤继续；
- 命令幂等：重复 confirm/cancel 不重复产生副作用，返回 `already_*`。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Iterator, Optional

from .control_db import transaction

# ── 状态与步骤 ──────────────────────────────────────────────────────────────

CREATED = "CREATED"
PREPARING = "PREPARING"
VALIDATING = "VALIDATING"
RUNNING_CANDIDATE = "RUNNING_CANDIDATE"
VERIFYING = "VERIFYING"
READY_TO_SWITCH = "READY_TO_SWITCH"
SWITCHING = "SWITCHING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
INTERRUPTED = "INTERRUPTED"
ROLLED_BACK = "ROLLED_BACK"

TASK_STATUSES: frozenset[str] = frozenset(
    {
        CREATED,
        PREPARING,
        VALIDATING,
        RUNNING_CANDIDATE,
        VERIFYING,
        READY_TO_SWITCH,
        SWITCHING,
        SUCCEEDED,
        FAILED,
        CANCELLED,
        INTERRUPTED,
        ROLLED_BACK,
    }
)
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {SUCCEEDED, FAILED, CANCELLED, INTERRUPTED, ROLLED_BACK}
)

TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    CREATED: frozenset({PREPARING, FAILED, CANCELLED, INTERRUPTED}),
    PREPARING: frozenset({VALIDATING, FAILED, CANCELLED, INTERRUPTED}),
    VALIDATING: frozenset({RUNNING_CANDIDATE, FAILED, CANCELLED, INTERRUPTED}),
    RUNNING_CANDIDATE: frozenset({VERIFYING, FAILED, CANCELLED, INTERRUPTED}),
    VERIFYING: frozenset({READY_TO_SWITCH, FAILED, CANCELLED, INTERRUPTED}),
    READY_TO_SWITCH: frozenset({SWITCHING, FAILED, CANCELLED, INTERRUPTED}),
    SWITCHING: frozenset({SUCCEEDED, FAILED, INTERRUPTED}),
    SUCCEEDED: frozenset({ROLLED_BACK}),
    FAILED: frozenset(),
    CANCELLED: frozenset(),
    INTERRUPTED: frozenset(),
    ROLLED_BACK: frozenset(),
}

#: 12 个固定步骤的执行顺序（设计 §6.3）。
STEP_NAMES: tuple[str, ...] = (
    "prepare_upload",
    "validate_factor",
    "validate_score",
    "build_release",
    "start_candidate_factor",
    "start_candidate_score",
    "warmup_candidate",
    "verify_candidate",
    "finish_observation",
    "wait_confirmation",
    "activate_release",
    "cleanup_old_runtime",
)
STEP_ORDER: dict[str, int] = {name: i + 1 for i, name in enumerate(STEP_NAMES)}

PENDING = "PENDING"
RUNNING = "RUNNING"
STEP_SUCCEEDED = "SUCCEEDED"
STEP_FAILED = "FAILED"
SKIPPED = "SKIPPED"
STEP_CANCELLED = "CANCELLED"

STEP_STATUSES: frozenset[str] = frozenset(
    {PENDING, RUNNING, STEP_SUCCEEDED, STEP_FAILED, SKIPPED, STEP_CANCELLED}
)

#: 步骤进入时对应的任务状态（重试从该步骤恢复时使用）。
STEP_ENTRY_STATUS: dict[str, str] = {
    "prepare_upload": PREPARING,
    "validate_factor": VALIDATING,
    "validate_score": VALIDATING,
    "build_release": VALIDATING,
    "start_candidate_factor": RUNNING_CANDIDATE,
    "start_candidate_score": RUNNING_CANDIDATE,
    "warmup_candidate": RUNNING_CANDIDATE,
    "verify_candidate": VERIFYING,
    "finish_observation": VERIFYING,
    "wait_confirmation": READY_TO_SWITCH,
    "activate_release": SWITCHING,
    "cleanup_old_runtime": SWITCHING,
}

OPERATIONS: frozenset[str] = frozenset({"upgrade", "rollback"})

#: 每个步骤最多尝试次数（设计 §7）。
MAX_STEP_ATTEMPTS = 3


class WorkflowError(ValueError):
    """任务状态机/编排错误基类。"""


class InvalidTransition(WorkflowError):
    def __init__(self, task_id: str, from_status: str, to_status: str) -> None:
        self.task_id = task_id
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(f"任务 {task_id} 不允许 {from_status} → {to_status}")


class TaskNotFound(WorkflowError):
    def __init__(self, task_id: str) -> None:
        super().__init__(f"任务不存在：{task_id}")


class ConcurrentTaskError(WorkflowError):
    def __init__(self, active_task_id: str) -> None:
        self.active_task_id = active_task_id
        super().__init__(
            f"已有活动任务 {active_task_id}；同一时间只允许一个升级/回滚任务"
        )


class StepAttemptsExhausted(WorkflowError):
    def __init__(self, step_name: str, attempts: int) -> None:
        super().__init__(f"步骤 {step_name} 已尝试 {attempts} 次，达到上限")


@contextmanager
def _maybe_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    if conn.in_transaction:
        yield conn
        return
    with transaction(conn) as tx:
        yield tx


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def plan_steps(
    operation: str,
    *,
    factor_changed: bool = True,
    score_changed: bool = True,
) -> dict[str, str]:
    """按任务类型生成步骤初始状态（未涉及组件的步骤标 SKIPPED）。

    - `rollback` 复用完整 12 步（决策 D9）；
    - 只换因子：`validate_score` / `start_candidate_score` 跳过，但
      `start_candidate_factor` 与 `warmup_candidate` 必须执行（D12 的反向同理：
      只换 Python 时 `start_candidate_score` 必执行）。
    """
    if operation not in OPERATIONS:
        raise WorkflowError(f"未知任务类型：{operation}")

    statuses = {name: PENDING for name in STEP_NAMES}
    if operation == "rollback":
        return statuses

    if not factor_changed:
        statuses["validate_factor"] = SKIPPED
        statuses["start_candidate_factor"] = SKIPPED
    if not score_changed:
        statuses["validate_score"] = SKIPPED
        statuses["start_candidate_score"] = SKIPPED
    return statuses


def create_task(
    conn: sqlite3.Connection,
    *,
    operation: str,
    base_release_id: Optional[str],
    target_release_id: Optional[str],
    created_by: str,
    parent_task_id: Optional[str] = None,
    factor_changed: bool = True,
    score_changed: bool = True,
    task_id: Optional[str] = None,
) -> str:
    """单事务内校验并发并插入任务 + 12 个步骤，返回 `task_id`。"""
    if operation not in OPERATIONS:
        raise WorkflowError(f"未知任务类型：{operation}")
    if not created_by.strip():
        raise WorkflowError("created_by 不能为空")

    new_id = task_id or str(uuid.uuid4())
    statuses = plan_steps(
        operation, factor_changed=factor_changed, score_changed=score_changed
    )
    now = _now()

    with _maybe_transaction(conn):
        active = conn.execute(
            "SELECT task_id FROM workflow_tasks WHERE status NOT IN ({}) LIMIT 1".format(
                ",".join("?" * len(TERMINAL_TASK_STATUSES))
            ),
            tuple(TERMINAL_TASK_STATUSES),
        ).fetchone()
        if active is not None:
            raise ConcurrentTaskError(active["task_id"])

        conn.execute(
            """INSERT INTO workflow_tasks
               (task_id, operation, base_release_id, target_release_id, status,
                current_step, parent_task_id, created_by, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                new_id,
                operation,
                base_release_id,
                target_release_id,
                CREATED,
                STEP_NAMES[0],
                parent_task_id,
                created_by,
                now,
                now,
            ),
        )
        for name in STEP_NAMES:
            step_status = statuses[name]
            finished = now if step_status == SKIPPED else None
            conn.execute(
                """INSERT INTO workflow_steps
                   (step_id, task_id, step_name, step_order, status, attempt_count,
                    retryable, last_error, started_at, finished_at)
                   VALUES (?, ?, ?, ?, ?, 0, 1, NULL, ?, ?)""",
                (
                    f"{new_id}:{STEP_ORDER[name]:02d}",
                    new_id,
                    name,
                    STEP_ORDER[name],
                    step_status,
                    now if step_status != SKIPPED else None,
                    finished,
                ),
            )
    return new_id


def get_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM workflow_tasks WHERE task_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise TaskNotFound(task_id)
    return row


def get_steps(conn: sqlite3.Connection, task_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM workflow_steps WHERE task_id = ? ORDER BY step_order",
            (task_id,),
        )
    )


def active_task(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    placeholders = ",".join("?" * len(TERMINAL_TASK_STATUSES))
    return conn.execute(
        "SELECT * FROM workflow_tasks WHERE status NOT IN ({}) "
        "ORDER BY created_at DESC LIMIT 1".format(placeholders),
        tuple(TERMINAL_TASK_STATUSES),
    ).fetchone()


def transition(
    conn: sqlite3.Connection,
    task_id: str,
    to_status: str,
    *,
    current_step: Optional[str] = None,
    force: bool = False,
) -> str:
    """推进任务状态；`force=True` 用于启动恢复（INTERRUPTED）等运维路径。"""
    if to_status not in TASK_STATUSES:
        raise WorkflowError(f"未知任务状态：{to_status}")
    task = get_task(conn, task_id)
    from_status = task["status"]
    if not force and to_status not in TASK_TRANSITIONS.get(from_status, frozenset()):
        raise InvalidTransition(task_id, from_status, to_status)
    now = _now()
    with _maybe_transaction(conn):
        conn.execute(
            """UPDATE workflow_tasks
               SET status = ?, current_step = COALESCE(?, current_step), updated_at = ?
               WHERE task_id = ?""",
            (to_status, current_step, now, task_id),
        )
    return to_status


def append_log(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    level: str,
    event_type: str,
    message: str,
    step_name: Optional[str] = None,
    details: Optional[dict] = None,
) -> None:
    """写一条过程日志（`task_logs.step_id` 用步骤名定位，步骤行可能尚未创建）。"""
    step_id = None
    if step_name is not None:
        row = conn.execute(
            "SELECT step_id FROM workflow_steps WHERE task_id = ? AND step_name = ?",
            (task_id, step_name),
        ).fetchone()
        step_id = row["step_id"] if row else None
    conn.execute(
        """INSERT INTO task_logs
           (task_id, step_id, level, event_type, message, details_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            task_id,
            step_id,
            level,
            event_type,
            message,
            json.dumps(details, ensure_ascii=False) if details is not None else None,
            _now(),
        ),
    )


def start_step(conn: sqlite3.Connection, task_id: str, step_name: str) -> str:
    """把步骤置 RUNNING 并返回 `step_id`；已达尝试上限则拒绝。"""
    step = _get_step(conn, task_id, step_name)
    if step["status"] == SKIPPED:
        return step["step_id"]
    attempts = step["attempt_count"]
    if step["status"] == STEP_FAILED and attempts >= MAX_STEP_ATTEMPTS:
        raise StepAttemptsExhausted(step_name, attempts)
    with _maybe_transaction(conn):
        conn.execute(
            """UPDATE workflow_steps
               SET status = ?, attempt_count = attempt_count + 1,
                   started_at = COALESCE(started_at, ?)
               WHERE step_id = ?""",
            (RUNNING, _now(), step["step_id"]),
        )
    return step["step_id"]


def finish_step(
    conn: sqlite3.Connection,
    task_id: str,
    step_name: str,
    status: str,
    *,
    result: Optional[dict] = None,
    error: Optional[str] = None,
) -> None:
    """结束步骤并写一条 attempt 记录（`attempt_no` 与步骤 attempt_count 对齐）。"""
    if status not in STEP_STATUSES:
        raise WorkflowError(f"未知步骤状态：{status}")
    step = _get_step(conn, task_id, step_name)
    now = _now()
    attempt_no = max(step["attempt_count"], 1)
    with _maybe_transaction(conn):
        conn.execute(
            """UPDATE workflow_steps
               SET status = ?, last_error = ?, finished_at = ?
               WHERE step_id = ?""",
            (status, error, now, step["step_id"]),
        )
        conn.execute(
            """INSERT INTO workflow_step_attempts
               (attempt_id, step_id, attempt_no, status, result_json, error,
                started_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                f"{step['step_id']}:{attempt_no:02d}",
                step["step_id"],
                attempt_no,
                status,
                json.dumps(result, ensure_ascii=False) if result is not None else None,
                error,
                step["started_at"] or now,
                now,
            ),
        )


def fail_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    step_name: Optional[str] = None,
    error: str,
) -> None:
    """步骤失败并终止任务（契约/哈希/ABI 类错误不重试，直接 FAILED）。"""
    with _maybe_transaction(conn):
        if step_name is not None:
            step = _get_step(conn, task_id, step_name)
            if step["status"] not in (SKIPPED,):
                finish_step(
                    conn,
                    task_id,
                    step_name,
                    STEP_FAILED,
                    error=error,
                )
        append_log(
            conn,
            task_id,
            level="ERROR",
            event_type="task_failed",
            message=error,
            step_name=step_name,
        )
        transition(conn, task_id, FAILED, current_step=step_name)


def request_cancel(conn: sqlite3.Connection, task_id: str) -> str:
    """取消任务；已终态时幂等返回 `already_<status>`。"""
    task = get_task(conn, task_id)
    status = task["status"]
    if status in TERMINAL_TASK_STATUSES:
        return f"already_{status.lower()}"
    if status == SWITCHING:
        raise WorkflowError("切换事务进行中，不能取消")
    with _maybe_transaction(conn):
        conn.execute(
            "UPDATE workflow_steps SET status = ?, finished_at = ? "
            "WHERE task_id = ? AND status IN (?, ?)",
            (STEP_CANCELLED, _now(), task_id, PENDING, RUNNING),
        )
        append_log(
            conn,
            task_id,
            level="WARN",
            event_type="task_cancelled",
            message="用户取消",
        )
        transition(conn, task_id, CANCELLED)
    return CANCELLED


def request_finish_observation(conn: sqlite3.Connection, task_id: str) -> str:
    """提前结束观察窗口（进入 `wait_confirmation`）。"""
    task = get_task(conn, task_id)
    status = task["status"]
    if status in (READY_TO_SWITCH, *TERMINAL_TASK_STATUSES):
        return f"already_{status.lower()}"
    if status != VERIFYING:
        raise WorkflowError(f"当前状态 {status} 不能结束观察")
    with _maybe_transaction(conn):
        append_log(
            conn,
            task_id,
            level="INFO",
            event_type="observation_finished",
            message="提前结束观察",
        )
        transition(conn, task_id, READY_TO_SWITCH, current_step="wait_confirmation")
        _mark_step(conn, task_id, "finish_observation", STEP_SUCCEEDED)
        _mark_step(conn, task_id, "wait_confirmation", RUNNING)
    return READY_TO_SWITCH


def request_retry(conn: sqlite3.Connection, task_id: str) -> dict:
    """重试失败任务：从第一个未完成步骤继续，`task_id` 不变。

    返回 `{"status": "retried"|"already_<x>", "resume_step": ...}`。
    """
    task = get_task(conn, task_id)
    if task["status"] in TERMINAL_TASK_STATUSES and task["status"] != FAILED:
        return {"status": f"already_{task['status'].lower()}", "resume_step": None}
    if task["status"] != FAILED:
        return {"status": f"already_{task['status'].lower()}", "resume_step": None}

    steps = get_steps(conn, task_id)
    resume = next(
        (s for s in steps if s["status"] not in (STEP_SUCCEEDED, SKIPPED)),
        None,
    )
    if resume is None:
        return {"status": "already_succeeded", "resume_step": None}
    if resume["attempt_count"] >= MAX_STEP_ATTEMPTS:
        raise StepAttemptsExhausted(resume["step_name"], resume["attempt_count"])

    target_status = STEP_ENTRY_STATUS[resume["step_name"]]
    with _maybe_transaction(conn):
        conn.execute(
            "UPDATE workflow_steps SET status = ?, last_error = NULL, finished_at = NULL "
            "WHERE step_id = ?",
            (PENDING, resume["step_id"]),
        )
        append_log(
            conn,
            task_id,
            level="INFO",
            event_type="task_retry",
            message=f"重试，从步骤 {resume['step_name']} 继续",
            step_name=resume["step_name"],
        )
        # 强制迁移（FAILED 没有出边），回到失败步骤所属阶段
        transition(conn, task_id, target_status, current_step=resume["step_name"], force=True)
    return {"status": "retried", "resume_step": resume["step_name"]}


def mark_succeeded(conn: sqlite3.Connection, task_id: str) -> None:
    """切换完成：`wait_confirmation`/`activate_release` 收尾 + 任务 SUCCEEDED。

    `wait_confirmation` 在这里收尾，而不是等执行器线程下一次轮询发现任务已
    SUCCEEDED：确认动作本身就是该步骤的“成功”，若留给后台线程补标，库里会
    出现“任务 SUCCEEDED 而 wait_confirmation 仍 RUNNING”的中间态（前端在终态
    停止轮询，会把该中间态冻结在页面上）。

    `cleanup_old_runtime` **不在这里假标**：它由真实清理（activation.run_cleanup_step）
    标记，否则看板会显示"已清理"而磁盘上旧段仍在。
    """
    with _maybe_transaction(conn):
        if _get_step(conn, task_id, "wait_confirmation")["status"] == RUNNING:
            _mark_step(conn, task_id, "wait_confirmation", STEP_SUCCEEDED)
        _mark_step(conn, task_id, "activate_release", STEP_SUCCEEDED)
        transition(conn, task_id, SUCCEEDED, current_step=None)


def mark_rolled_back(conn: sqlite3.Connection, task_id: str) -> None:
    """把历史升级任务标记为已回滚（只用于看板/审计）。"""
    task = get_task(conn, task_id)
    if task["status"] != SUCCEEDED:
        raise InvalidTransition(task_id, task["status"], ROLLED_BACK)
    transition(conn, task_id, ROLLED_BACK)


def _get_step(conn: sqlite3.Connection, task_id: str, step_name: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM workflow_steps WHERE task_id = ? AND step_name = ?",
        (task_id, step_name),
    ).fetchone()
    if row is None:
        raise WorkflowError(f"任务 {task_id} 没有步骤 {step_name}")
    return row


def _mark_step(
    conn: sqlite3.Connection, task_id: str, step_name: str, status: str
) -> None:
    step = _get_step(conn, task_id, step_name)
    conn.execute(
        "UPDATE workflow_steps SET status = ?, finished_at = ? WHERE step_id = ?",
        (status, _now() if status in (STEP_SUCCEEDED, SKIPPED) else None, step["step_id"]),
    )


@dataclass(frozen=True)
class TaskPlan:
    """任务快照（API 层组装响应时复用）。"""

    task: sqlite3.Row
    steps: tuple[sqlite3.Row, ...]
    logs: tuple[sqlite3.Row, ...] = ()

    @property
    def task_id(self) -> str:
        return self.task["task_id"]

    @property
    def status(self) -> str:
        return self.task["status"]


def build_plan(conn: sqlite3.Connection, task_id: str, *, log_limit: int = 200) -> TaskPlan:
    logs = conn.execute(
        "SELECT * FROM task_logs WHERE task_id = ? ORDER BY log_id DESC LIMIT ?",
        (task_id, log_limit),
    ).fetchall()
    return TaskPlan(
        task=get_task(conn, task_id),
        steps=tuple(get_steps(conn, task_id)),
        logs=tuple(reversed(logs)),
    )


def step_names() -> Iterable[str]:
    return STEP_NAMES

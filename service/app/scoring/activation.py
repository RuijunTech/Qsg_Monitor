"""切换事务与激活边界（P4-06）。

一次切换必须在**一个 SQLite 事务**里完成：`runtime_state` 指针推进 + 任务标记
`SUCCEEDED` + 步骤收尾。提交后才通知消费者切换 `actual_release_id`（D5，
内存操作，不重新读库），因此不存在「库已切换、消费者仍写旧段」的中间态。

旧段回收交给 `cleanup_old_runtime`：只有消费者已过位点（或显式确认已排空）才删除，
否则保留到下一次清理，避免丢帧。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Optional

from . import audit, runtime_state, supervisor_ops, workflow
from ..supervisor import segment_manager


class ActivationError(RuntimeError):
    """切换前置条件不满足。"""


@dataclass
class ActivationResult:
    release_id: str
    previous_release_id: Optional[str]
    factor_segment: str
    score_segment: str
    activation_seq: int
    old_factor_segment: Optional[str]
    old_score_segment: Optional[str]

    def as_dict(self) -> dict:
        return {
            "release_id": self.release_id,
            "previous_release_id": self.previous_release_id,
            "factor_segment": self.factor_segment,
            "score_segment": self.score_segment,
            "activation_seq": self.activation_seq,
            "old_factor_segment": self.old_factor_segment,
            "old_score_segment": self.old_score_segment,
        }


def activate_release(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    release_id: Optional[str] = None,
    factor_segment: Optional[str] = None,
    score_segment: Optional[str] = None,
    actor: str = "system",
    consumer=None,
) -> ActivationResult:
    """执行切换；重复确认幂等（任务已 SUCCEEDED 时直接返回当前状态）。"""
    task = workflow.get_task(conn, task_id)
    state = runtime_state.get_runtime_state(conn)
    release_id = release_id or state.candidate_release_id or task["target_release_id"]
    if not release_id:
        raise ActivationError("没有可切换的目标 release")

    if task["status"] == workflow.SUCCEEDED and state.actual_release_id == release_id:
        return ActivationResult(
            release_id=release_id,
            previous_release_id=state.previous_release_id,
            factor_segment=state.active_factor_segment or "",
            score_segment=state.active_score_segment or "",
            activation_seq=state.activation_seq,
            old_factor_segment=None,
            old_score_segment=None,
        )
    if task["status"] not in (workflow.READY_TO_SWITCH, workflow.SWITCHING):
        raise ActivationError(
            f"任务状态 {task['status']} 不允许切换（需 READY_TO_SWITCH/SWITCHING）"
        )

    previous = state.actual_release_id
    old_factor = state.active_factor_segment
    old_score = state.active_score_segment

    # 切换 = 停旧正式链 → 候选链路转正（角色迁移）→ 再翻指针。
    # 顺序不能反：转正前旧正式链仍在跑，会与候选链写同一批段。
    supervisor_ops.stop_main_chains()
    try:
        promoted = supervisor_ops.promote_candidate(
            task_id=task_id, release_id=release_id
        )
    except supervisor_ops.SupervisorOpsError as exc:
        raise ActivationError(str(exc)) from exc
    if promoted:
        # 以 supervisor 实际起的那条链为准（新 main 分数段 + 原因子段）
        factor_segment = promoted.get("factor_segment") or factor_segment
        score_segment = promoted.get("score_segment") or score_segment

    new_state = runtime_state.activate(
        conn,
        release_id=release_id,
        task_id=task_id,
        factor_segment=factor_segment,
        score_segment=score_segment,
        on_activated=lambda: _finish_task(conn, task_id),
    )

    audit.record_event(
        conn,
        action="scoring.activate",
        actor=actor,
        task_id=task_id,
        target_type="release",
        target_id=release_id,
        message="正式版本切换完成",
        details={
            "previous_release_id": previous,
            "factor_segment": new_state.active_factor_segment,
            "score_segment": new_state.active_score_segment,
            "activation_seq": new_state.activation_seq,
        },
    )
    if consumer is not None:
        consumer.set_actual_release(
            release_id, task_id=task_id, activation_seq=new_state.activation_seq
        )
    return ActivationResult(
        release_id=release_id,
        previous_release_id=previous,
        factor_segment=new_state.active_factor_segment or "",
        score_segment=new_state.active_score_segment or "",
        activation_seq=new_state.activation_seq,
        old_factor_segment=old_factor,
        old_score_segment=old_score,
    )


def _finish_task(conn: sqlite3.Connection, task_id: str) -> None:
    """同一事务内推进到 SUCCEEDED（READY_TO_SWITCH → SWITCHING → SUCCEEDED）。"""
    status = workflow.get_task(conn, task_id)["status"]
    if status == workflow.READY_TO_SWITCH:
        workflow.transition(
            conn, task_id, workflow.SWITCHING, current_step="activate_release"
        )
    workflow.mark_succeeded(conn, task_id)


def cleanup_old_runtime(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    old_factor_segment: Optional[str],
    old_score_segment: Optional[str],
    consumers_drained: bool = True,
    actor: str = "system",
) -> dict:
    """删除旧段；`consumers_drained=False` 时保留并记日志。"""
    removed: list[str] = []
    kept: list[str] = []
    for name in (old_factor_segment, old_score_segment):
        if not name:
            continue
        if not consumers_drained:
            kept.append(name)
            continue
        try:
            if segment_manager.delete_segment(name, conn=conn):
                removed.append(name)
        except Exception:  # noqa: BLE001 - 清理失败不应让切换回滚
            kept.append(name)
    audit.record_event(
        conn,
        action="scoring.cleanup",
        actor=actor,
        task_id=task_id,
        message="清理旧运行段",
        details={"removed": removed, "kept": kept, "consumers_drained": consumers_drained},
    )
    return {"removed": removed, "kept": kept}


def cleanup_after_activation(
    conn: sqlite3.Connection, *, task_id: str, actor: str = "system"
) -> dict:
    """切换后的真实清理（§7.5）：删掉不再被指针引用的旧正式段。

    与 :func:`cleanup_old_runtime` 的区别：不再需要调用方记住旧段名，而是
    以 `runtime_state.active_*` 为唯一真相——凡是被引用的段一律保留（消费者
    可能还没过位点），其余 `role=main` 的 ACTIVE 段/因子表都属于上一代。
    候选段不在这里删：它们由失败/取消收口（supervisor `stop --purge`）负责。
    """
    state = runtime_state.get_runtime_state(conn)
    protected = {
        name
        for name in (state.active_factor_segment, state.active_score_segment)
        if name
    }
    removed: list[str] = []
    kept: list[str] = []

    rows = conn.execute(
        "SELECT shared_memory_name FROM score_segments WHERE status = 'ACTIVE'"
    ).fetchall()
    for row in rows:
        name = row["shared_memory_name"]
        if not name or name in protected:
            continue
        if not name.startswith("qsg_score_main_"):
            continue
        try:
            if segment_manager.delete_segment(name, conn=conn):
                removed.append(name)
        except Exception:  # noqa: BLE001 - 清理失败不应让切换失败
            kept.append(name)

    if os.getenv("QSG_CLEANUP_PURGE_FACTORS", "1") not in {"0", "false", "False", ""}:
        base = segment_manager.shm_dir()
        for child in sorted(base.glob("qsg_factors_main_*")):
            name = child.name
            if name in protected or name.endswith((".flink", ".json")):
                continue
            try:
                if segment_manager.delete_segment(name, conn=conn):
                    removed.append(name)
            except Exception:  # noqa: BLE001
                kept.append(name)
            for suffix in (".flink", ".json"):
                (base / f"{name}{suffix}").unlink(missing_ok=True)

    audit.record_event(
        conn,
        action="scoring.cleanup",
        actor=actor,
        task_id=task_id,
        message="清理旧运行段",
        details={"removed": removed, "kept": kept},
    )
    return {"removed": removed, "kept": kept}


def run_cleanup_step(
    conn: sqlite3.Connection, *, task_id: str, actor: str = "system"
) -> dict:
    """执行 `cleanup_old_runtime` 步骤。

    两条路径共用：执行器已经 `start_step` 过（status=RUNNING）时只做清理，
    由执行器收尾；确认接口直接调用时自行 start/finish。
    """
    row = conn.execute(
        "SELECT status FROM workflow_steps WHERE task_id = ? AND step_name = ?",
        (task_id, "cleanup_old_runtime"),
    ).fetchone()
    status = row["status"] if row else None
    if status == workflow.STEP_SUCCEEDED:
        return {"removed": [], "kept": [], "already": True}
    own_step = status in (None, workflow.PENDING, workflow.STEP_FAILED)
    if own_step:
        workflow.start_step(conn, task_id, "cleanup_old_runtime")
    try:
        result = cleanup_after_activation(conn, task_id=task_id, actor=actor)
    except Exception as exc:  # noqa: BLE001 - 任务已切换成功，清理失败不回滚
        error = f"{type(exc).__name__}: {exc}"
        if own_step:
            workflow.finish_step(
                conn, task_id, "cleanup_old_runtime", workflow.STEP_FAILED, error=error
            )
        return {"removed": [], "kept": [], "error": error}
    if own_step:
        workflow.finish_step(
            conn, task_id, "cleanup_old_runtime", workflow.STEP_SUCCEEDED, result=result
        )
    return result

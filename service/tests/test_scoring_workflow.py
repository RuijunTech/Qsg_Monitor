"""P1-04：任务状态机、步骤编排、重试与幂等命令。"""

import sqlite3

import pytest

from app.scoring import workflow


def _new_task(conn, **kwargs):
    params = dict(
        operation="upgrade",
        base_release_id="11111111-1111-4111-8111-111111111111",
        target_release_id="22222222-2222-4222-8222-222222222222",
        created_by="user_demo",
    )
    params.update(kwargs)
    return workflow.create_task(conn, **params)


def test_create_task_inserts_twelve_ordered_steps(control_conn):
    task_id = _new_task(control_conn)
    task = workflow.get_task(control_conn, task_id)
    assert task["status"] == workflow.CREATED
    steps = workflow.get_steps(control_conn, task_id)
    assert [s["step_name"] for s in steps] == list(workflow.STEP_NAMES)
    assert [s["step_order"] for s in steps] == list(range(1, 13))
    assert all(s["status"] == workflow.PENDING for s in steps)


def test_second_active_task_rejected(control_conn):
    first = _new_task(control_conn)
    with pytest.raises(workflow.ConcurrentTaskError) as exc:
        _new_task(control_conn)
    assert exc.value.active_task_id == first


def test_terminal_task_allows_new_one(control_conn):
    first = _new_task(control_conn)
    workflow.transition(control_conn, first, workflow.PREPARING)
    workflow.transition(control_conn, first, workflow.FAILED)
    second = _new_task(control_conn)
    assert second != first
    assert workflow.active_task(control_conn)["task_id"] == second


def test_illegal_transition_rejected(control_conn):
    task_id = _new_task(control_conn)
    with pytest.raises(workflow.InvalidTransition):
        workflow.transition(control_conn, task_id, workflow.SUCCEEDED)


def test_full_happy_path(control_conn):
    task_id = _new_task(control_conn)
    path = [
        workflow.PREPARING,
        workflow.VALIDATING,
        workflow.RUNNING_CANDIDATE,
        workflow.VERIFYING,
        workflow.READY_TO_SWITCH,
        workflow.SWITCHING,
    ]
    for status in path:
        workflow.transition(control_conn, task_id, status)
    workflow.mark_succeeded(control_conn, task_id)
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.SUCCEEDED
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["activate_release"] == workflow.STEP_SUCCEEDED
    # 清理步骤不再假标（P0-4）：必须由真实清理执行后才变 SUCCEEDED
    assert statuses["cleanup_old_runtime"] == workflow.PENDING

    from app.scoring import activation

    activation.run_cleanup_step(control_conn, task_id=task_id)
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["cleanup_old_runtime"] == workflow.STEP_SUCCEEDED


def test_skip_plan_for_factor_only_and_score_only(control_conn):
    factor_only = _new_task(control_conn, score_changed=False)
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, factor_only)}
    assert statuses["validate_score"] == workflow.SKIPPED
    assert statuses["start_candidate_score"] == workflow.SKIPPED
    assert statuses["validate_factor"] == workflow.PENDING

    workflow.transition(control_conn, factor_only, workflow.FAILED)
    score_only = _new_task(control_conn, factor_changed=False)
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, score_only)}
    assert statuses["validate_factor"] == workflow.SKIPPED
    assert statuses["start_candidate_factor"] == workflow.SKIPPED
    assert statuses["start_candidate_score"] == workflow.PENDING


def test_rollback_plan_runs_all_steps(control_conn):
    task_id = _new_task(
        control_conn,
        operation="rollback",
        factor_changed=False,
        score_changed=False,
    )
    steps = workflow.get_steps(control_conn, task_id)
    assert all(s["status"] == workflow.PENDING for s in steps)


def test_step_attempts_recorded_and_capped(control_conn):
    task_id = _new_task(control_conn)
    workflow.transition(control_conn, task_id, workflow.PREPARING)
    step = "prepare_upload"
    for i in range(workflow.MAX_STEP_ATTEMPTS):
        workflow.start_step(control_conn, task_id, step)
        workflow.finish_step(
            control_conn, task_id, step, workflow.STEP_FAILED, error=f"boom-{i}"
        )
    rows = control_conn.execute(
        "SELECT attempt_no, error FROM workflow_step_attempts WHERE step_id = ? ORDER BY attempt_no",
        (f"{task_id}:01",),
    ).fetchall()
    assert [r["attempt_no"] for r in rows] == [1, 2, 3]
    with pytest.raises(workflow.StepAttemptsExhausted):
        workflow.start_step(control_conn, task_id, step)


def test_fail_task_marks_step_and_task(control_conn):
    task_id = _new_task(control_conn)
    workflow.transition(control_conn, task_id, workflow.PREPARING)
    workflow.start_step(control_conn, task_id, "prepare_upload")
    workflow.fail_task(
        control_conn, task_id, step_name="prepare_upload", error="sha mismatch"
    )
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.FAILED
    steps = {s["step_name"]: s for s in workflow.get_steps(control_conn, task_id)}
    assert steps["prepare_upload"]["status"] == workflow.STEP_FAILED
    assert steps["prepare_upload"]["last_error"] == "sha mismatch"


def test_retry_resumes_from_first_incomplete_step(control_conn):
    task_id = _new_task(control_conn)
    workflow.transition(control_conn, task_id, workflow.PREPARING)
    workflow.start_step(control_conn, task_id, "prepare_upload")
    workflow.finish_step(control_conn, task_id, "prepare_upload", workflow.STEP_SUCCEEDED)
    workflow.transition(control_conn, task_id, workflow.VALIDATING)
    workflow.start_step(control_conn, task_id, "validate_factor")
    workflow.fail_task(control_conn, task_id, step_name="validate_factor", error="abi mismatch")

    result = workflow.request_retry(control_conn, task_id)
    assert result == {"status": "retried", "resume_step": "validate_factor"}
    task = workflow.get_task(control_conn, task_id)
    assert task["status"] == workflow.VALIDATING
    assert task["current_step"] == "validate_factor"
    steps = {s["step_name"]: s for s in workflow.get_steps(control_conn, task_id)}
    assert steps["prepare_upload"]["status"] == workflow.STEP_SUCCEEDED
    assert steps["validate_factor"]["status"] == workflow.PENDING

    # 再次重试已被拒绝（未失败）
    assert workflow.request_retry(control_conn, task_id)["status"] == "already_validating"


def test_cancel_is_idempotent_and_skips_remaining_steps(control_conn):
    task_id = _new_task(control_conn)
    assert workflow.request_cancel(control_conn, task_id) == workflow.CANCELLED
    assert workflow.request_cancel(control_conn, task_id) == "already_cancelled"
    steps = workflow.get_steps(control_conn, task_id)
    assert all(s["status"] == workflow.STEP_CANCELLED for s in steps)


def test_cancel_blocked_during_switching(control_conn):
    task_id = _new_task(control_conn)
    for status in (
        workflow.PREPARING,
        workflow.VALIDATING,
        workflow.RUNNING_CANDIDATE,
        workflow.VERIFYING,
        workflow.READY_TO_SWITCH,
        workflow.SWITCHING,
    ):
        workflow.transition(control_conn, task_id, status)
    with pytest.raises(workflow.WorkflowError):
        workflow.request_cancel(control_conn, task_id)


def test_finish_observation_moves_to_ready(control_conn):
    task_id = _new_task(control_conn)
    for status in (
        workflow.PREPARING,
        workflow.VALIDATING,
        workflow.RUNNING_CANDIDATE,
        workflow.VERIFYING,
    ):
        workflow.transition(control_conn, task_id, status)
    assert workflow.request_finish_observation(control_conn, task_id) == workflow.READY_TO_SWITCH
    assert workflow.request_finish_observation(control_conn, task_id) == "already_ready_to_switch"


def test_logs_attached_to_step(control_conn):
    task_id = _new_task(control_conn)
    workflow.append_log(
        control_conn,
        task_id,
        level="INFO",
        event_type="upload",
        message="收到上传",
        step_name="prepare_upload",
    )
    rows = control_conn.execute(
        "SELECT * FROM task_logs WHERE task_id = ?", (task_id,)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["step_id"] == f"{task_id}:01"
    plan = workflow.build_plan(control_conn, task_id)
    assert plan.status == workflow.CREATED
    assert len(plan.steps) == 12
    assert len(plan.logs) == 1


def test_unknown_operation_rejected(control_conn):
    with pytest.raises(workflow.WorkflowError):
        workflow.create_task(
            control_conn,
            operation="downgrade",
            base_release_id=None,
            target_release_id=None,
            created_by="user_demo",
        )


def test_missing_task_raises(control_conn):
    with pytest.raises(workflow.TaskNotFound):
        workflow.get_task(control_conn, "no-such-task")


def test_rolled_back_requires_succeeded(control_conn):
    task_id = _new_task(control_conn)
    with pytest.raises(workflow.InvalidTransition):
        workflow.mark_rolled_back(control_conn, task_id)
    for status in (
        workflow.PREPARING,
        workflow.VALIDATING,
        workflow.RUNNING_CANDIDATE,
        workflow.VERIFYING,
        workflow.READY_TO_SWITCH,
        workflow.SWITCHING,
    ):
        workflow.transition(control_conn, task_id, status)
    workflow.mark_succeeded(control_conn, task_id)
    workflow.mark_rolled_back(control_conn, task_id)
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.ROLLED_BACK


def test_step_rows_are_unique(control_conn):
    task_id = _new_task(control_conn)
    with pytest.raises(sqlite3.IntegrityError):
        control_conn.execute(
            """INSERT INTO workflow_steps
               (step_id, task_id, step_name, step_order, status, attempt_count, retryable)
               VALUES (?, ?, ?, 13, 'PENDING', 0, 1)""",
            (f"{task_id}:13", task_id, "prepare_upload"),
        )


def test_mark_succeeded_closes_wait_confirmation(control_conn):
    """确认即 wait_confirmation 成功：不能留 RUNNING 到任务终态之后。"""
    task_id = _new_task(control_conn)
    for status in (
        workflow.PREPARING,
        workflow.VALIDATING,
        workflow.RUNNING_CANDIDATE,
        workflow.VERIFYING,
    ):
        workflow.transition(control_conn, task_id, status)
    workflow.request_finish_observation(control_conn, task_id)
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["wait_confirmation"] == workflow.RUNNING

    workflow.transition(control_conn, task_id, workflow.SWITCHING)
    workflow.mark_succeeded(control_conn, task_id)
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["wait_confirmation"] == workflow.STEP_SUCCEEDED
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.SUCCEEDED

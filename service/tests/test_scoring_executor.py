"""P1-05：步骤执行器（重试/退避/永久失败/取消/恢复）。"""

import pytest

from app.scoring import executor, workflow


def _task(conn, **kwargs):
    params = dict(
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="user_demo",
    )
    params.update(kwargs)
    return workflow.create_task(conn, **params)


def _ok(ctx):
    ctx.log("done")
    return {"ok": True}


def test_run_step_success(control_conn):
    task_id = _task(control_conn)
    sleeps = []
    outcome = executor.run_step(
        control_conn, task_id, "prepare_upload", _ok, sleep=sleeps.append
    )
    assert outcome.status == workflow.STEP_SUCCEEDED
    assert outcome.attempts == 1
    assert sleeps == []
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.PREPARING


def test_transient_failure_retries_with_backoff(control_conn):
    task_id = _task(control_conn)
    sleeps = []
    calls = []

    def flaky(ctx):
        calls.append(ctx.attempt_no)
        if len(calls) < 3:
            raise executor.StepFailure("supervisor busy", code="supervisor_unavailable")
        return {"attempt": ctx.attempt_no}

    outcome = executor.run_step(
        control_conn, task_id, "prepare_upload", flaky, sleep=sleeps.append
    )
    assert outcome.status == workflow.STEP_SUCCEEDED
    assert outcome.attempts == 3
    assert calls == [1, 2, 3]
    assert sleeps == [1.0, 5.0]

    rows = control_conn.execute(
        "SELECT attempt_no, status FROM workflow_step_attempts WHERE step_id = ? ORDER BY attempt_no",
        (f"{task_id}:01",),
    ).fetchall()
    assert [(r["attempt_no"], r["status"]) for r in rows] == [
        (1, workflow.STEP_FAILED),
        (2, workflow.STEP_FAILED),
        (3, workflow.STEP_SUCCEEDED),
    ]


def test_permanent_failure_not_retried(control_conn):
    task_id = _task(control_conn)
    sleeps = []

    def bad(ctx):
        raise executor.StepFailure("hash mismatch", code="hash_mismatch")

    outcome = executor.run_step(
        control_conn, task_id, "prepare_upload", bad, sleep=sleeps.append
    )
    assert outcome.status == workflow.STEP_FAILED
    assert outcome.attempts == 1
    assert sleeps == []
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.FAILED
    assert "hash mismatch" in outcome.error


def test_transient_failure_exhausts_attempts(control_conn):
    task_id = _task(control_conn)
    sleeps = []

    def always_timeout(ctx):
        raise executor.StepFailure("timeout", code="timeout")

    outcome = executor.run_step(
        control_conn, task_id, "prepare_upload", always_timeout, sleep=sleeps.append
    )
    assert outcome.status == workflow.STEP_FAILED
    assert outcome.attempts == workflow.MAX_STEP_ATTEMPTS
    assert sleeps == [1.0, 5.0]
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.FAILED


def test_unexpected_exception_marked_failed(control_conn):
    task_id = _task(control_conn)

    def boom(ctx):
        raise RuntimeError("handler bug")

    outcome = executor.run_step(control_conn, task_id, "prepare_upload", boom, sleep=lambda s: None)
    assert outcome.status == workflow.STEP_FAILED
    assert "handler bug" in outcome.error
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.FAILED


def test_skipped_step_not_executed(control_conn):
    task_id = _task(control_conn, score_changed=False)
    calls = []

    def handler(ctx):
        calls.append(ctx.step_name)

    outcome = executor.run_step(
        control_conn, task_id, "validate_score", handler, sleep=lambda s: None
    )
    assert outcome.status == workflow.SKIPPED
    assert calls == []


def test_cancelled_task_raises(control_conn):
    task_id = _task(control_conn)
    workflow.request_cancel(control_conn, task_id)
    with pytest.raises(executor.StepCancelled):
        executor.run_step(control_conn, task_id, "prepare_upload", _ok, sleep=lambda s: None)


def test_run_task_executes_in_order_and_skips_missing(control_conn):
    task_id = _task(control_conn, score_changed=False)
    seen = []

    def make(name):
        def handler(ctx):
            seen.append(name)
            return {"step": name}

        return handler

    handlers = {
        "prepare_upload": make("prepare_upload"),
        "validate_factor": make("validate_factor"),
        "build_release": make("build_release"),
        "start_candidate_factor": make("start_candidate_factor"),
        "warmup_candidate": make("warmup_candidate"),
        "verify_candidate": make("verify_candidate"),
        "finish_observation": make("finish_observation"),
        "wait_confirmation": make("wait_confirmation"),
    }
    result = executor.run_task(
        control_conn, task_id, handlers, sleep=lambda s: None, stop_after="warmup_candidate"
    )
    assert seen == [
        "prepare_upload",
        "validate_factor",
        "build_release",
        "start_candidate_factor",
        "warmup_candidate",
    ]
    assert result.status == workflow.RUNNING_CANDIDATE
    assert result.failed_step is None

    statuses = {s.step_name: s.status for s in result.steps}
    assert statuses["validate_score"] == workflow.SKIPPED
    assert statuses["start_candidate_score"] == workflow.SKIPPED


def test_run_task_stops_on_permanent_failure(control_conn):
    task_id = _task(control_conn)
    called = []

    def failing(ctx):
        called.append(ctx.step_name)
        raise executor.StepFailure("bad abi", code="abi_mismatch")

    def never(ctx):
        called.append(ctx.step_name)
        return {}

    handlers = {
        "prepare_upload": lambda ctx: {},
        "validate_factor": failing,
        "validate_score": never,
    }
    result = executor.run_task(
        control_conn,
        task_id,
        handlers,
        sleep=lambda s: None,
    )
    assert result.status == workflow.FAILED
    assert result.failed_step == "validate_factor"
    assert "validate_score" not in called


def test_run_task_resumes_after_retry(control_conn):
    task_id = _task(control_conn)
    calls = []
    fail_once = {"done": False}

    def prepare(ctx):
        calls.append("prepare")
        return {}

    def validate(ctx):
        calls.append("validate")
        if not fail_once["done"]:
            fail_once["done"] = True
            raise executor.StepFailure("timeout", code="timeout")
        return {}

    handlers = {"prepare_upload": prepare, "validate_factor": validate}
    result = executor.run_task(control_conn, task_id, handlers, sleep=lambda s: None)
    assert result.status == workflow.VALIDATING
    assert calls == ["prepare", "validate", "validate"]

    resumed = executor.run_task(control_conn, task_id, handlers, sleep=lambda s: None)
    assert resumed.status == workflow.VALIDATING
    assert calls.count("prepare") == 1  # 已成功步骤不重跑


def test_permanent_failure_purges_candidate_runtime(control_conn, monkeypatch):
    """P0-4：永久失败要停候选链并删段，否则孤儿链继续写段（~0.9GB/h）。"""
    from app.scoring import runtime_state

    task_id = _task(control_conn)
    runtime_state.set_candidate(
        control_conn,
        task_id=task_id,
        release_id="22222222-2222-4222-8222-222222222222",
        factor_segment="qsg_factors_candidate_x",
        score_segment="qsg_score_candidate_x_1",
    )
    calls = []
    monkeypatch.setattr(
        "app.scoring.supervisor_ops.discard_candidate",
        lambda tid: calls.append(tid) or ["qsg_score_candidate_x_1"],
    )

    def bad(ctx):
        raise executor.StepFailure("hash mismatch", code="hash_mismatch")

    outcome = executor.run_step(control_conn, task_id, "prepare_upload", bad)
    assert outcome.status == workflow.STEP_FAILED
    assert calls == [task_id]

    state = runtime_state.get_runtime_state(control_conn)
    assert state.candidate_release_id is None
    assert state.candidate_score_segment is None
    row = control_conn.execute(
        "SELECT details_json FROM task_logs WHERE task_id = ? AND event_type = 'runtime_purged'",
        (task_id,),
    ).fetchone()
    assert row is not None and "qsg_score_candidate_x_1" in row["details_json"]

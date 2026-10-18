"""P0：任务 driver 与 12 步 handler 打通。"""

from io import BytesIO
import zipfile

import pytest

from app.runner.score_writer import ScoreWriter
from app.scoring import handlers, release_builder, runtime_state, task_runner, workflow
from app.scoring import uploads
from app.scoring.executor import StepContext
from app.supervisor import segment_manager

TASK = "44444444-4444-4444-8444-444444444444"
REL = "55555555-5555-4555-8555-555555555555"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("QSG_SCORING_TASK_RUNNER", "0")


def _task(conn, **kwargs):
    params = dict(
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="ops",
        task_id=TASK,
    )
    params.update(kwargs)
    return workflow.create_task(conn, **params)


def _ctx(task_id=TASK, **options):
    return StepContext(
        conn=options.pop("conn"),
        task_id=task_id,
        step_name="test",
        attempt_no=1,
        options=options,
    )


def test_task_runner_advances_all_steps(control_conn):
    task_id = _task(control_conn)
    calls = []

    def handler(ctx):
        calls.append(ctx.step_name)
        return {"ok": True}

    runner = task_runner.TaskRunner(
        control_conn,
        handlers={name: handler for name in workflow.STEP_NAMES},
        poll_interval=0,
    )
    result = runner.run_once()
    assert result is not None
    assert calls == list(workflow.STEP_NAMES)
    assert result.status == workflow.SWITCHING
    assert len(calls) == len(workflow.STEP_NAMES)
    runner.run_once()
    assert len(calls) == len(workflow.STEP_NAMES)


def _create_upgrade(control_conn, tmp_path):
    factor_session = uploads.create_session(control_conn, operator_id="ops")
    for name in release_builder.FACTOR_NAMES:
        uploads.save_upload(
            control_conn,
            session_id=factor_session,
            kind=uploads.KIND_FACTOR,
            filename=f"lib{name}_signal.so",
            stream=BytesIO(b"\x7fELF" + name.encode()),
        )
    pyz_session = uploads.create_session(control_conn, operator_id="ops")
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("__main__.py", "def predict(rows):\n    return [{} for _ in rows]\n")
    buffer.seek(0)
    uploads.save_upload(
        control_conn,
        session_id=pyz_session,
        kind=uploads.KIND_SCORE,
        filename="limit_up.pyz",
        stream=buffer,
    )
    from app.scoring import tasks

    created = tasks.create_upgrade_task(
        control_conn,
        operator_id="ops",
        factor_session_id=factor_session,
        score_session_id=pyz_session,
    )
    return created.task_id


def test_build_release_from_uploads(control_conn, tmp_path):
    task_id = _create_upgrade(control_conn, tmp_path)
    fake = {
        "validate_factor": lambda ctx: {"ok": True},
        "validate_score": lambda ctx: {"ok": True},
    }
    mapping = handlers.default_handlers()
    mapping.update(fake)
    from app.scoring.executor import run_task

    result = run_task(
        control_conn,
        task_id,
        mapping,
        ctx_options={},
        sleep=lambda s: None,
        stop_after="build_release",
    )
    assert result.failed_step is None
    task = workflow.get_task(control_conn, task_id)
    assert task["target_release_id"]
    row = control_conn.execute(
        "SELECT * FROM releases WHERE release_id = ?", (task["target_release_id"],)
    ).fetchone()
    assert row is not None and row["status"] == "READY"
    assert (row["manifest_path"]) and row["manifest_path"].endswith("release.json")


class _FakeSupervisor:
    token = "test-token"

    def __init__(self, factor_segment, score_segment):
        self.factor_segment = factor_segment
        self.score_segment = score_segment

    def start_chain(self, spec, *, timeout=60.0):
        assert spec["role"] == "candidate"
        return {
            "task_id": spec["task_id"],
            "role": "candidate",
            "factor_segment": self.factor_segment,
            "score_segment": self.score_segment,
            "runner": {"running": True, "pid": 123},
        }

    def list_chains(self):
        return []


def test_candidate_verify_then_activate(control_conn, tmp_path):
    task_id = _task(control_conn, target_release_id=REL)
    control_conn.execute(
        "INSERT INTO releases (release_id, factor_release_id, score_release_id, "
        "factor_schema_version, score_input_schema_version, score_output_schema_version, "
        "manifest_path, status, created_by) VALUES (?, 'f1', 's1', 4, 4, 1, '/x', 'READY', 'ops')",
        (REL,),
    )
    for name in ("factor", "score"):
        control_conn.execute(
            "UPDATE workflow_steps SET status = 'SUCCEEDED' WHERE task_id = ? AND step_order <= 7",
            (task_id,),
        )
    control_conn.execute(
        "UPDATE workflow_tasks SET status = ? WHERE task_id = ?",
        (workflow.RUNNING_CANDIDATE, task_id),
    )
    control_conn.execute(
        "UPDATE workflow_steps SET status = 'PENDING' WHERE task_id = ? AND step_order >= 8",
        (task_id,),
    )

    factor_segment = f"qsg_factors_candidate_{task_id}"
    score_segment = f"qsg_score_candidate_{task_id}_1"
    segment_manager.create_factor_segment(role="candidate", task_id=task_id)
    score = segment_manager.create_score_segment(
        role="candidate", task_id=task_id, seq=1, release_id=REL, conn=control_conn
    )
    writer = ScoreWriter(score.path, release_id=REL, task_id=task_id)
    writer.append(trade_date=20261020, ts_code="000001.SZ", score=0.8)
    writer.append(trade_date=20261020, ts_code="000002.SZ", score=0.7)

    # 让验证轮次之间有新帧，满足连续 3 轮非空
    def tick(_interval):
        writer.append(
            trade_date=20261020,
            ts_code=f"00000{writer.stats.last_seq + 3}.SZ",
            score=0.6,
        )

    fake = _FakeSupervisor(factor_segment, score_segment)
    ctx = StepContext(
        conn=control_conn,
        task_id=task_id,
        step_name="start_candidate_factor",
        attempt_no=1,
        options={
            "supervisor_client": fake,
            "score_segment": score_segment,
            "factor_segment": factor_segment,
            "verify_rounds": 3,
            "verify_interval": 0,
            "after_hours": "1",
            "sleep": tick,
        },
    )
    started = handlers.start_candidate_factor(ctx)
    assert started["score_segment"] == score_segment
    state = runtime_state.get_runtime_state(control_conn)
    assert state.candidate_release_id == REL

    ctx.step_name = "verify_candidate"
    outcome = handlers.verify_candidate(ctx)
    assert outcome["passed"] is True, outcome

    control_conn.execute(
        "UPDATE workflow_tasks SET status = 'READY_TO_SWITCH' WHERE task_id = ?",
        (task_id,),
    )
    result = handlers.activate_release(ctx)
    assert result["release_id"] == REL
    state = runtime_state.get_runtime_state(control_conn)
    assert state.actual_release_id == REL
    assert state.activation_seq == 1
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.SUCCEEDED
    # 切换即真实清理（不再由 mark_succeeded 假标）
    assert "cleanup" in result
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["cleanup_old_runtime"] == workflow.STEP_SUCCEEDED


def test_warmup_timeout_reports_configured_window(control_conn, monkeypatch):
    """超时信息要报配置的等待窗口，而不是 deadline 减当前时刻的负数。"""
    task_id = _task(control_conn)

    class EmptyReader:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def all_frames(self):
            return []

    class FakeTime:
        t = 0.0

        @classmethod
        def monotonic(cls):
            cls.t += 1.0
            return cls.t

        @staticmethod
        def sleep(_seconds):
            return None

    monkeypatch.setattr(handlers, "ScoreSegmentReader", EmptyReader)
    monkeypatch.setattr(handlers, "time", FakeTime)

    with pytest.raises(handlers.StepFailure) as excinfo:
        handlers.warmup_candidate(
            _ctx(
                conn=control_conn,
                score_segment="qsg_score_candidate_x_1",
                warmup_timeout=2,
                poll_interval=0,
            )
        )
    assert str(excinfo.value) == "候选在 2s 内没有产出分数帧"
    assert excinfo.value.transient is True


def test_cleanup_handler_registered_and_activation_runs_cleanup(control_conn, monkeypatch):
    """§7.5：cleanup_old_runtime 必须是真 handler，切换后真实清理并标记步骤。"""
    from app.scoring import activation

    assert "cleanup_old_runtime" in handlers.DEFAULT_HANDLERS
    task_id = _task(control_conn)
    calls = []
    monkeypatch.setattr(
        activation,
        "cleanup_after_activation",
        lambda conn, *, task_id, actor="system": (
            calls.append(task_id) or {"removed": ["x"], "kept": []}
        ),
    )

    result = activation.run_cleanup_step(control_conn, task_id=task_id)

    assert calls == [task_id]
    assert result["removed"] == ["x"]
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["cleanup_old_runtime"] == workflow.STEP_SUCCEEDED

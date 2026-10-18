"""P0：正式分数消费常驻循环与启动恢复。"""

import pytest

from app.persistence.schema import init_immutable_db
from app.runner.score_writer import ScoreWriter
from app.scoring import consumer_runtime, lifecycle, runtime_state, workflow
from app.supervisor import segment_manager

REL = "66666666-6666-4666-8666-666666666666"
TASK = "77777777-7777-4777-8777-777777777777"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("QSG_SCORING_TASK_RUNNER", "0")
    monkeypatch.setenv("QSG_SCORING_CONSUMER", "0")
    monkeypatch.setenv("IMMUTABLE_DB", str(tmp_path / "state.db"))


def test_consumer_writes_only_active_release(control_conn, tmp_path):
    db_path = tmp_path / "state.db"
    init_immutable_db(str(db_path))
    segment = segment_manager.create_score_segment(
        role="main", task_id="formal", seq=1, release_id=REL, conn=control_conn
    )
    writer = ScoreWriter(segment.path, release_id=REL, task_id=TASK)
    writer.append(trade_date=20261020, ts_code="000001.SZ", score=0.88, seal_prob=0.5)
    # 异版本帧必须被过滤：直接写第 2 帧（同段只能有一个 writer 持有 seq）
    from app.scoring import segments as segment_format

    frame = segment_format.ScoreFrame(
        seq=2,
        flags=1,
        trade_date=20261020,
        ts_code="000002.SZ",
        score=0.11,
        seal_prob=0.0,
        input_ts=0,
        produced_at=1,
        release_id="88888888-8888-4888-8888-888888888888",
        task_id=TASK,
        strategy_id="limit_up",
    )
    with open(segment.path, "r+b") as fh:
        fh.seek(segment_format.SCORE_HEADER_SIZE + segment_format.SCORE_FRAME_SIZE)
        fh.write(segment_format.pack_frame(frame))

    with control_conn:
        control_conn.execute(
            "UPDATE runtime_state SET actual_release_id = ?, active_score_segment = ?, "
            "active_task_id = ?, activation_seq = 3 WHERE singleton_id = 1",
            (REL, segment.name, TASK),
        )
    runtime = consumer_runtime.ConsumerRuntime(
        control_conn, db_path, strategy_id="limit_up_runner", poll_interval=0
    )
    runtime.poll_once()
    # strategy_score 在 immutable 库；control_conn 不是同一个库
    import sqlite3

    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT ts_code, score, release_id, activation_seq, strategy_id FROM strategy_score"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    ts_code, score, release_id, seq, strategy_id = rows[0]
    assert (ts_code, release_id, seq, strategy_id) == (
        "000001.SZ",
        REL,
        3,
        "limit_up_runner",
    )
    assert score == pytest.approx(0.88, abs=1e-6)
    assert runtime.status()["written"] == 1
    runtime.stop()


def test_startup_marks_active_task_interrupted(control_conn):
    task_id = workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="ops",
        task_id=TASK,
    )
    workflow.transition(control_conn, task_id, workflow.PREPARING, current_step="prepare_upload")
    result = lifecycle.startup_scoring()
    assert result.errors == []
    assert result.warnings
    assert (
        workflow.get_task(control_conn, task_id)["status"] == workflow.INTERRUPTED
    )


def test_consumer_resumes_from_saved_position(control_conn, tmp_path):
    db_path = tmp_path / "state.db"
    init_immutable_db(str(db_path))
    segment = segment_manager.create_score_segment(
        role="main", task_id="formal", seq=1, release_id=REL, conn=control_conn
    )
    writer = ScoreWriter(segment.path, release_id=REL, task_id=TASK)
    writer.append(trade_date=20261020, ts_code="000001.SZ", score=0.8, seal_prob=0.5)
    with control_conn:
        control_conn.execute(
            "UPDATE runtime_state SET actual_release_id = ?, active_score_segment = ?, "
            "active_task_id = ?, activation_seq = 1 WHERE singleton_id = 1",
            (REL, segment.name, TASK),
        )
    first = consumer_runtime.ConsumerRuntime(control_conn, db_path, poll_interval=0)
    first.poll_once()
    assert first.status()["written"] == 1

    restarted = consumer_runtime.ConsumerRuntime(control_conn, db_path, poll_interval=0)
    restarted.poll_once()
    assert restarted.status()["read"] == 0
    assert restarted.status()["written"] == 0

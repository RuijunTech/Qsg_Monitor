"""P1-06：runtime_state 单例读写与激活事务（设计 §8）。"""

import pytest

from app.scoring import runtime_state as rs

TASK = "task-11111111"
REL1 = "11111111-1111-4111-8111-111111111111"
REL2 = "22222222-2222-4222-8222-222222222222"


def test_singleton_created_by_init(control_conn):
    state = rs.get_runtime_state(control_conn)
    assert state.singleton_id == 1
    assert state.state == rs.STATE_STOPPED
    assert state.activation_seq == 0
    assert state.generation == 0
    assert state.actual_release_id is None


def test_set_and_clear_candidate(control_conn):
    state = rs.set_candidate(
        control_conn,
        task_id=TASK,
        release_id=REL2,
        factor_segment="qsg_factors_candidate_task-11111111",
        score_segment="qsg_score_candidate_task-11111111_1",
    )
    assert state.candidate_release_id == REL2
    assert state.active_task_id == TASK
    assert state.desired_release_id == REL2
    assert state.actual_release_id is None

    cleared = rs.clear_candidate(control_conn)
    assert cleared.candidate_release_id is None
    assert cleared.active_task_id is None
    assert cleared.candidate_factor_segment is None


def test_clear_candidate_keep_task(control_conn):
    rs.set_candidate(control_conn, task_id=TASK, release_id=REL2)
    cleared = rs.clear_candidate(control_conn, keep_active_task=True)
    assert cleared.active_task_id == TASK


def test_activate_promotes_candidate_and_bumps_sequences(control_conn):
    rs.set_candidate(
        control_conn,
        task_id=TASK,
        release_id=REL2,
        factor_segment="qsg_factors_main_task-11111111",
        score_segment="qsg_score_main_task-11111111_1",
    )
    before = rs.get_runtime_state(control_conn)
    state = rs.activate(control_conn, release_id=REL2, task_id=TASK)
    assert state.actual_release_id == REL2
    assert state.desired_release_id == REL2
    assert state.candidate_release_id is None
    assert state.candidate_factor_segment is None
    assert state.active_factor_segment == "qsg_factors_main_task-11111111"
    assert state.active_score_segment == "qsg_score_main_task-11111111_1"
    assert state.activation_seq == before.activation_seq + 1
    assert state.generation == before.generation + 1
    assert state.state == rs.STATE_RUNNING


def test_activate_rejects_release_mismatch(control_conn):
    rs.set_candidate(control_conn, task_id=TASK, release_id=REL1)
    with pytest.raises(rs.RuntimeStateError):
        rs.activate(control_conn, release_id=REL2, task_id=TASK)


def test_activate_requires_segments(control_conn):
    rs.set_candidate(control_conn, task_id=TASK, release_id=REL2)
    with pytest.raises(rs.RuntimeStateError):
        rs.activate(control_conn, release_id=REL2, task_id=TASK)


def test_second_activation_tracks_previous_release(control_conn):
    rs.set_candidate(
        control_conn,
        task_id=TASK,
        release_id=REL1,
        factor_segment="qsg_factors_main_a",
        score_segment="qsg_score_main_a_1",
    )
    rs.activate(control_conn, release_id=REL1, task_id=TASK)

    rs.set_candidate(
        control_conn,
        task_id="task-2",
        release_id=REL2,
        factor_segment="qsg_factors_main_b",
        score_segment="qsg_score_main_b_1",
    )
    state = rs.activate(control_conn, release_id=REL2, task_id="task-2")
    assert state.actual_release_id == REL2
    assert state.previous_release_id == REL1
    assert state.activation_seq == 2


def test_activate_requires_running_candidate_transaction_atomicity(control_conn):
    """事务内失败不留半截状态（段缺失在进入事务前拦截）。"""
    rs.set_candidate(control_conn, task_id=TASK, release_id=REL2, score_segment="s")
    with pytest.raises(rs.RuntimeStateError):
        rs.activate(control_conn, release_id=REL2, task_id=TASK)
    state = rs.get_runtime_state(control_conn)
    assert state.candidate_release_id == REL2
    assert state.actual_release_id is None
    assert state.activation_seq == 0


def test_update_state_rejects_unknown_field(control_conn):
    with pytest.raises(rs.RuntimeStateError):
        rs.update_state(control_conn, nonsense=1)


def test_update_state_rejects_unknown_state(control_conn):
    with pytest.raises(rs.RuntimeStateError):
        rs.update_state(control_conn, state="BANANA")


def test_update_state_writes_fields(control_conn):
    state = rs.update_state(
        control_conn,
        desired_release_id=REL1,
        state=rs.STATE_DEGRADED,
    )
    assert state.desired_release_id == REL1
    assert state.state == rs.STATE_DEGRADED
    assert state.updated_at


def test_force_state(control_conn):
    assert rs.force_state(control_conn, rs.STATE_FAILED).state == rs.STATE_FAILED


def test_activate_without_candidate_for_initialization(control_conn):
    state = rs.activate_without_candidate(
        control_conn,
        release_id=REL1,
        factor_segment="qsg_factors_main_init",
        score_segment="qsg_score_main_init_1",
    )
    assert state.actual_release_id == REL1
    assert state.active_factor_segment == "qsg_factors_main_init"
    assert state.activation_seq == 1

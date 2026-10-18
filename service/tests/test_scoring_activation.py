"""P4-06：切换事务与激活边界（原子性、消费者推进、旧段回收）。"""

import pytest

from app.scoring import activation, runtime_state, workflow
from app.supervisor import segment_manager as sm

REL1 = "11111111-1111-4111-8111-111111111111"
REL2 = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


class FakeConsumer:
    def __init__(self):
        self.calls = []

    def set_actual_release(self, release_id, *, task_id, activation_seq):
        self.calls.append((release_id, task_id, activation_seq))


def _ready_task(conn, *, base=REL1, target=REL2):
    runtime_state.activate_without_candidate(
        conn,
        release_id=base,
        factor_segment="qsg_factors_main_old",
        score_segment="qsg_score_main_old_1",
    )
    task_id = workflow.create_task(
        conn,
        operation="upgrade",
        base_release_id=base,
        target_release_id=target,
        created_by="ops",
    )
    with workflow._maybe_transaction(conn):
        workflow.transition(
            conn,
            task_id,
            workflow.READY_TO_SWITCH,
            current_step="wait_confirmation",
            force=True,
        )
    runtime_state.set_candidate(
        conn,
        task_id=task_id,
        release_id=target,
        factor_segment="qsg_factors_candidate_new",
        score_segment="qsg_score_candidate_new_1",
    )
    return task_id


def test_activate_is_atomic_and_advances_consumer(control_conn):
    task_id = _ready_task(control_conn)
    consumer = FakeConsumer()
    result = activation.activate_release(
        control_conn, task_id=task_id, actor="admin_demo", consumer=consumer
    )
    state = runtime_state.get_runtime_state(control_conn)
    assert state.actual_release_id == REL2
    assert state.previous_release_id == REL1
    assert state.active_factor_segment == "qsg_factors_candidate_new"
    assert state.activation_seq == 2
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.SUCCEEDED
    assert consumer.calls == [(REL2, task_id, 2)]
    assert result.old_score_segment == "qsg_score_main_old_1"


def test_reactivation_is_idempotent(control_conn):
    task_id = _ready_task(control_conn)
    first = activation.activate_release(control_conn, task_id=task_id)
    second = activation.activate_release(control_conn, task_id=task_id)
    assert second.activation_seq == first.activation_seq
    assert runtime_state.get_runtime_state(control_conn).activation_seq == 2


def test_wrong_status_rejected(control_conn):
    task_id = workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=REL2,
        created_by="ops",
    )
    with pytest.raises(activation.ActivationError):
        activation.activate_release(control_conn, task_id=task_id)


def test_missing_target_rejected(control_conn):
    task_id = workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="ops",
    )
    with pytest.raises(activation.ActivationError):
        activation.activate_release(control_conn, task_id=task_id)


def test_cleanup_only_when_drained(control_conn):
    task_id = _ready_task(control_conn)
    activation.activate_release(control_conn, task_id=task_id)
    factor = sm.create_factor_segment(role="main", task_id="old", slot_count=8, slot_size=1600)
    score = sm.create_score_segment(
        role="main", task_id="old", seq=1, release_id=REL1, capacity=4
    )
    kept = activation.cleanup_old_runtime(
        control_conn,
        task_id=task_id,
        old_factor_segment=factor.name,
        old_score_segment=score.name,
        consumers_drained=False,
    )
    assert kept["removed"] == [] and len(kept["kept"]) == 2

    (control_conn.execute("SELECT 1"))
    removed = activation.cleanup_old_runtime(
        control_conn,
        task_id=task_id,
        old_factor_segment=factor.name,
        old_score_segment=score.name,
        consumers_drained=True,
    )
    assert len(removed["removed"]) == 2


def test_activation_promotes_before_switching_pointer(control_conn, monkeypatch):
    """切换顺序：先停旧正式链 → 候选转正（角色迁移）→ 再翻指针。"""
    task_id = _ready_task(control_conn)
    order = []

    def fake_stop_main():
        order.append("stop_main")
        return []

    def fake_promote(*, task_id, release_id):
        order.append(("promote", task_id, release_id))
        return {
            "role": "main",
            "factor_segment": "qsg_factors_candidate_new",
            "score_segment": "qsg_score_main_new_2",
        }

    monkeypatch.setattr(activation.supervisor_ops, "stop_main_chains", fake_stop_main)
    monkeypatch.setattr(activation.supervisor_ops, "promote_candidate", fake_promote)

    result = activation.activate_release(control_conn, task_id=task_id)

    assert order == ["stop_main", ("promote", task_id, REL2)]
    state = runtime_state.get_runtime_state(control_conn)
    # 指针取 supervisor 实际转正后的段（新 main 分数段 + 原因子段）
    assert state.active_factor_segment == "qsg_factors_candidate_new"
    assert state.active_score_segment == "qsg_score_main_new_2"
    assert state.candidate_score_segment is None
    assert result.score_segment == "qsg_score_main_new_2"
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.SUCCEEDED


def test_activation_does_not_promote_when_already_succeeded(control_conn, monkeypatch):
    task_id = _ready_task(control_conn)
    calls = []
    monkeypatch.setattr(
        activation.supervisor_ops,
        "promote_candidate",
        lambda **kwargs: calls.append(kwargs) or {
            "factor_segment": "qsg_factors_candidate_new",
            "score_segment": "qsg_score_main_new_2",
        },
    )
    monkeypatch.setattr(activation.supervisor_ops, "stop_main_chains", lambda: [])
    activation.activate_release(control_conn, task_id=task_id)
    activation.activate_release(control_conn, task_id=task_id)
    assert len(calls) == 1


def test_promote_failure_aborts_switch_and_keeps_ready_state(control_conn, monkeypatch):
    task_id = _ready_task(control_conn)

    def boom(**_kwargs):
        raise activation.supervisor_ops.SupervisorOpsError("候选链路转正失败：runner 起不来")

    monkeypatch.setattr(activation.supervisor_ops, "promote_candidate", boom)
    monkeypatch.setattr(activation.supervisor_ops, "stop_main_chains", lambda: [])

    with pytest.raises(activation.ActivationError, match="runner 起不来"):
        activation.activate_release(control_conn, task_id=task_id)

    state = runtime_state.get_runtime_state(control_conn)
    assert state.actual_release_id == REL1  # 指针没动
    assert state.candidate_release_id == REL2
    assert workflow.get_task(control_conn, task_id)["status"] == workflow.READY_TO_SWITCH


def test_cleanup_after_activation_deletes_only_unreferenced_main_segments(control_conn):
    """P0-4：以 runtime_state 指针为唯一真相，删旧正式段、留活跃段。"""
    task_id = _ready_task(control_conn)
    activation.activate_release(control_conn, task_id=task_id)
    active = runtime_state.get_runtime_state(control_conn)
    old_score = sm.create_score_segment(
        role="main", task_id="oldtask", seq=1, release_id=REL1, capacity=4,
        conn=control_conn,
    )
    old_factor = sm.create_factor_segment(
        role="main", task_id="oldtask", slot_count=8, slot_size=1600
    )
    stale_candidate = sm.create_score_segment(
        role="candidate", task_id="task2", seq=1, release_id=REL2, capacity=4,
        conn=control_conn,
    )

    result = activation.cleanup_after_activation(control_conn, task_id=task_id)

    assert old_score.name in result["removed"]
    assert old_factor.name in result["removed"]
    assert active.active_score_segment not in result["removed"]
    # 候选段由 stop --purge 负责，清理步骤不碰
    assert stale_candidate.name not in result["removed"]
    assert (sm.shm_dir() / stale_candidate.name).exists()


def test_run_cleanup_step_marks_step_succeeded(control_conn):
    task_id = _ready_task(control_conn)
    activation.activate_release(control_conn, task_id=task_id)
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["cleanup_old_runtime"] == workflow.PENDING

    result = activation.run_cleanup_step(control_conn, task_id=task_id)
    assert "removed" in result
    statuses = {s["step_name"]: s["status"] for s in workflow.get_steps(control_conn, task_id)}
    assert statuses["cleanup_old_runtime"] == workflow.STEP_SUCCEEDED

    again = activation.run_cleanup_step(control_conn, task_id=task_id)
    assert again.get("already") is True


def test_cleanup_after_activation_keeps_segments_still_referenced(control_conn):
    """消费者可能还在读旧段：清理由指针保护，不做激进删除。"""
    task_id = _ready_task(control_conn)
    activation.activate_release(control_conn, task_id=task_id)
    active = runtime_state.get_runtime_state(control_conn)

    result = activation.cleanup_after_activation(control_conn, task_id=task_id)

    assert active.active_factor_segment not in result["removed"]
    assert active.active_score_segment not in result["removed"]

"""P4-07：旧链路下线预检。"""

import pytest

from app.scoring import cutover, runtime_state

REL = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("QSG_SCORE_ENABLED", "1")


def test_not_ready_without_release(control_conn):
    report = cutover.precheck_cutover(control_conn)
    assert report.can_disable_legacy is False
    assert report.new_chain_ready is False
    assert any("actual_release_id" in b for b in report.blocking)
    assert report.legacy_enabled is True


def test_ready_with_active_segment(control_conn, tmp_path):
    shm = tmp_path / "shm"
    shm.mkdir(exist_ok=True)
    name = "qsg_score_main_task_1"
    (shm / name).write_bytes(b"\0" * 16)
    runtime_state.activate_without_candidate(
        control_conn, release_id=REL, factor_segment="f", score_segment=name
    )
    report = cutover.precheck_cutover(control_conn)
    assert report.segment_present is True
    assert report.blocking == []
    assert report.can_disable_legacy is True


def test_candidate_blocks_cutover(control_conn, tmp_path):
    shm = tmp_path / "shm"
    shm.mkdir(exist_ok=True)
    (shm / "s1").write_bytes(b"\0")
    runtime_state.activate_without_candidate(
        control_conn, release_id=REL, factor_segment="f", score_segment="s1"
    )
    runtime_state.set_candidate(
        control_conn, task_id="t", release_id=REL, score_segment="s2"
    )
    report = cutover.precheck_cutover(control_conn)
    assert any("候选" in b for b in report.blocking)
    assert report.can_disable_legacy is False


def test_legacy_env_flag(monkeypatch):
    monkeypatch.setenv("QSG_SCORE_ENABLED", "0")
    assert cutover.legacy_enabled() is False
    assert cutover.runtime_mode() == "runner"


def test_runtime_mode_override(monkeypatch):
    monkeypatch.setenv("QSG_SCORE_ENABLED", "0")
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "in_process")
    assert cutover.legacy_enabled() is True
    assert cutover.runtime_mode() == "in_process"
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "runner")
    assert cutover.legacy_enabled() is False


def test_record_cutover_writes_audit(control_conn, tmp_path):
    shm = tmp_path / "shm"
    shm.mkdir(exist_ok=True)
    (shm / "s1").write_bytes(b"\0")
    runtime_state.activate_without_candidate(
        control_conn, release_id=REL, factor_segment="f", score_segment="s1"
    )
    payload = cutover.record_cutover(control_conn, actor="ops")
    assert payload["action"] == "scoring.cutover"
    assert payload["details"]["can_disable_legacy"] is True
    from app.scoring import audit

    events = audit.read_audit_file(audit.audit_log_path())
    assert any(e["action"] == "scoring.cutover" for e in events)

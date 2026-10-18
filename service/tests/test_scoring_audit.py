"""P1-07：任务审计（task_logs）与无任务审计（JSONL）、结构化日志。"""

import json
import logging

import pytest

from app.scoring import audit, workflow


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _task(control_conn):
    task_id = workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id="11111111-1111-4111-8111-111111111111",
        created_by="alice",
    )
    return workflow.get_task(control_conn, task_id)


def test_task_event_goes_to_task_logs(control_conn):
    task = _task(control_conn)
    payload = audit.record_event(
        control_conn,
        action="confirm_switch",
        actor="alice",
        task_id=task["task_id"],
        target_type="release",
        target_id="22222222-2222-4222-8222-222222222222",
        message="确认切换",
        details={"activation_seq": 3},
    )
    assert payload["actor"] == "alice"
    row = control_conn.execute(
        "SELECT * FROM task_logs WHERE task_id = ? AND event_type = 'audit.confirm_switch'",
        (task["task_id"],),
    ).fetchone()
    assert row is not None
    assert json.loads(row["details_json"])["details"]["activation_seq"] == 3
    assert audit.audit_log_path().exists() is False


def test_events_without_task_use_jsonl():
    audit.record_event(
        None,
        action="upload",
        actor="bob",
        target_type="upload_session",
        target_id="s1",
        message="上传因子文件",
        details={"filename": "liblimit_up_time_signal.so"},
    )
    events = audit.read_audit_file(audit.audit_log_path())
    assert len(events) == 1
    assert events[0]["action"] == "upload"
    assert events[0]["details"]["filename"].endswith(".so")


def test_list_task_events_orders_and_filters(control_conn):
    task = _task(control_conn)
    for action in ("create_task", "confirm_switch", "activate_release"):
        audit.record_event(
            control_conn, action=action, actor="alice", task_id=task["task_id"]
        )
    events = audit.list_task_events(control_conn, task_id=task["task_id"])
    assert [e["event_type"] for e in events] == [
        "audit.create_task",
        "audit.confirm_switch",
        "audit.activate_release",
    ]
    only = audit.list_task_events(control_conn, task_id=task["task_id"], action="confirm_switch")
    assert len(only) == 1
    assert events[0]["details"]["task_id"] == task["task_id"]


def test_record_event_validation(control_conn):
    with pytest.raises(ValueError):
        audit.record_event(control_conn, action="", actor="alice")
    with pytest.raises(ValueError):
        audit.record_event(control_conn, action="x", actor="")


def test_configure_logging_json(tmp_path):
    log_file = tmp_path / "qsg.log"
    audit.configure_logging(log_path=log_file, level="INFO")
    audit.get_logger("qsg.test", task_id="t1", actor="alice").info("hello %s", "world")
    for handler in logging.getLogger("qsg.test").handlers:
        handler.flush()
    payload = json.loads(log_file.read_text().strip().splitlines()[-1])
    assert payload["message"] == "hello world"
    assert payload["task_id"] == "t1"
    assert payload["actor"] == "alice"


def test_configure_logging_idempotent(tmp_path):
    log_file = tmp_path / "qsg.log"
    audit.configure_logging(log_path=log_file)
    audit.configure_logging(log_path=log_file)
    assert len(logging.getLogger("qsg").handlers) == 2

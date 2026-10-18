"""P5-02 / P5-03：任务命令、幂等/409、权限与审计。"""

import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth.schemas import TokenPayload
from app.scoring import commands, router_admin, runtime_state, workflow
from app.scoring.auth import require_admin

REL1 = "11111111-1111-4111-8111-111111111111"
REL2 = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))


def _client(conn, *, roles=("user", "admin")):
    app = FastAPI()
    app.include_router(router_admin.router)
    app.dependency_overrides[router_admin.get_conn] = lambda: conn
    app.dependency_overrides[require_admin] = lambda: TokenPayload(
        user_id="admin_demo", tenant_id="tenant_demo", roles=list(roles)
    )
    return TestClient(app)


def _clear_active(conn):
    placeholders = ",".join("?" * len(workflow.TERMINAL_TASK_STATUSES))
    conn.execute(
        f"UPDATE workflow_tasks SET status = 'CANCELLED' "
        f"WHERE status NOT IN ({placeholders})",
        tuple(workflow.TERMINAL_TASK_STATUSES),
    )


def _task(conn, *, status=None, target=REL2, base=REL1):
    _clear_active(conn)
    task_id = workflow.create_task(
        conn,
        operation="upgrade",
        base_release_id=base,
        target_release_id=target,
        created_by="ops",
    )
    if status:
        with workflow._maybe_transaction(conn):
            workflow.transition(conn, task_id, status, current_step=None, force=True)
    return task_id


def _audit_rows(conn, task_id):
    rows = conn.execute(
        "SELECT * FROM task_logs WHERE task_id = ? AND event_type LIKE 'audit.%'",
        (task_id,),
    ).fetchall()
    return [(r["event_type"], json.loads(r["details_json"] or "{}")) for r in rows]


def test_finish_observation(control_conn):
    task_id = _task(control_conn, status=workflow.VERIFYING)
    response = _client(control_conn).post(
        f"/admin/scoring/tasks/{task_id}/finish-observation"
    )
    assert response.status_code == 200
    assert response.json()["status"] == workflow.READY_TO_SWITCH
    again = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/finish-observation")
    assert again.status_code == 200
    assert again.json()["status"].startswith("already_")

    wrong = _task(control_conn)
    assert (
        _client(control_conn).post(f"/admin/scoring/tasks/{wrong}/finish-observation").status_code
        == 409
    )
    assert (
        _client(control_conn).post("/admin/scoring/tasks/missing/finish-observation").status_code
        == 404
    )


def test_confirm_activates_and_is_idempotent(control_conn):
    runtime_state.activate_without_candidate(
        control_conn,
        release_id=REL1,
        factor_segment="qsg_factors_main_old",
        score_segment="qsg_score_main_old_1",
    )
    task_id = _task(control_conn, status=workflow.READY_TO_SWITCH)
    runtime_state.set_candidate(
        control_conn,
        task_id=task_id,
        release_id=REL2,
        factor_segment="qsg_factors_candidate_new",
        score_segment="qsg_score_candidate_new_1",
    )
    first = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/confirm")
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["release_id"] == REL2
    assert payload["previous_release_id"] == REL1
    assert payload["activation_seq"] == 2

    again = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/confirm")
    assert again.status_code == 200
    assert again.json()["activation_seq"] == 2

    audits = _audit_rows(control_conn, task_id)
    confirm_audits = [d for e, d in audits if e == "audit.task.confirm"]
    assert confirm_audits
    assert confirm_audits[0]["details"]["result"] == "activated"
    assert confirm_audits[0]["details"]["request_time"]


def test_confirm_wrong_state_409(control_conn):
    task_id = _task(control_conn)
    assert _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/confirm").status_code == 409


def test_cancel_and_idempotent(control_conn):
    task_id = _task(control_conn)
    response = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == workflow.CANCELLED
    again = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/cancel")
    assert again.json()["status"] == "already_cancelled"


def test_retry_failed_task(control_conn):
    task_id = _task(control_conn, status=workflow.VALIDATING)
    with workflow._maybe_transaction(control_conn):
        workflow.fail_task(control_conn, task_id, error="boom")
    response = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/retry")
    assert response.status_code == 200
    assert response.json()["status"] == "retried"
    assert response.json()["resume_step"] == "prepare_upload"

    not_failed = _task(control_conn)
    assert (
        _client(control_conn).post(f"/admin/scoring/tasks/{not_failed}/retry").status_code == 200
    )
    assert (
        _client(control_conn).post(f"/admin/scoring/tasks/{not_failed}/retry").json()[
            "status"
        ].startswith("already_")
    )


def test_rollback_command_with_skip_observation(control_conn):
    control_conn.execute(
        "INSERT INTO releases (release_id, factor_release_id, score_release_id, "
        "factor_schema_version, score_input_schema_version, score_output_schema_version, "
        "manifest_path, status, created_by) VALUES (?,'f1','s1',4,4,1,'/x','READY','ops')",
        (REL1,),
    )
    response = _client(control_conn).post(
        "/admin/scoring/commands/rollback",
        json={"target_release_id": REL1, "skip_observation": True},
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["operation"] == "rollback"
    assert payload["skip_observation"] is True
    assert commands.skip_observation_requested(control_conn, payload["task_id"]) is True


def test_rollback_unknown_release_422(control_conn):
    response = _client(control_conn).post(
        "/admin/scoring/commands/rollback", json={"target_release_id": "missing"}
    )
    assert response.status_code == 422


def test_admin_role_not_required_by_default(monkeypatch):
    monkeypatch.delenv("QSG_SCORING_REQUIRE_ADMIN", raising=False)
    user = require_admin(TokenPayload(user_id="u", tenant_id="t", roles=["user"]))
    assert user.user_id == "u"


def test_admin_role_required_when_enabled(monkeypatch):
    monkeypatch.setenv("QSG_SCORING_REQUIRE_ADMIN", "1")
    with pytest.raises(HTTPException) as exc:
        require_admin(TokenPayload(user_id="u", tenant_id="t", roles=["user"]))
    assert exc.value.status_code == 403


def test_unauthenticated_401():
    app = FastAPI()
    app.include_router(router_admin.router)
    response = TestClient(app).post("/admin/scoring/tasks/x/cancel")
    assert response.status_code == 401


def test_admin_fixture_exists():
    from app.auth.fixtures import USERS

    assert "admin" in USERS["admin"]["roles"]


def test_cancel_purges_candidate_runtime(control_conn, monkeypatch):
    """P0-4：取消也要停候选链 + 删段，并把回收结果回报给调用方。"""
    task_id = _task(control_conn, status=workflow.RUNNING_CANDIDATE)
    runtime_state.set_candidate(
        control_conn,
        task_id=task_id,
        release_id=REL2,
        factor_segment="qsg_factors_candidate_y",
        score_segment="qsg_score_candidate_y_1",
    )
    calls = []
    monkeypatch.setattr(
        "app.scoring.supervisor_ops.discard_candidate",
        lambda tid: calls.append(tid) or ["qsg_score_candidate_y_1"],
    )

    response = _client(control_conn).post(f"/admin/scoring/tasks/{task_id}/cancel")

    assert response.status_code == 200
    assert response.json()["purged"] == ["qsg_score_candidate_y_1"]
    assert calls == [task_id]
    state = runtime_state.get_runtime_state(control_conn)
    assert state.candidate_release_id is None

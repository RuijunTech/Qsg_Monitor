"""P5-01：管理查询接口（runtime_state / releases / task 详情 / aliases）。"""

import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.schemas import TokenPayload
from app.scoring import aliases, router_admin, runtime_state, tasks, uploads, workflow
from app.scoring.auth import require_admin
from fixtures.scoring.build_fixtures import build_score_pyz


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _client(conn):
    app = FastAPI()
    app.include_router(router_admin.router)
    app.dependency_overrides[router_admin.get_conn] = lambda: conn
    app.dependency_overrides[require_admin] = lambda: TokenPayload(
        user_id="admin_demo", tenant_id="tenant_demo", roles=["admin"]
    )
    return TestClient(app)


def test_state_endpoint(control_conn):
    runtime_state.activate_without_candidate(
        control_conn,
        release_id="r1",
        factor_segment="qsg_factors_main_t1",
        score_segment="qsg_score_main_t1_1",
    )
    response = _client(control_conn).get("/admin/scoring/state")
    assert response.status_code == 200
    payload = response.json()
    assert payload["actual_release_id"] == "r1"
    assert payload["active_factor_segment"] == "qsg_factors_main_t1"
    assert payload["activation_seq"] == 1


def test_releases_endpoint(control_conn):
    control_conn.execute(
        "INSERT INTO releases (release_id, factor_release_id, score_release_id, "
        "factor_schema_version, score_input_schema_version, score_output_schema_version, "
        "manifest_path, status, created_by) VALUES ('r1','f1','s1',4,4,1,'/x','READY','ops')"
    )
    response = _client(control_conn).get("/admin/scoring/releases")
    assert response.status_code == 200
    assert [r["release_id"] for r in response.json()] == ["r1"]
    assert _client(control_conn).get("/admin/scoring/releases?limit=0").status_code == 400


def test_task_detail_endpoint(control_conn, tmp_path):
    session = uploads.create_session(control_conn, "admin_demo")
    pyz = build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    uploads.save_upload(
        control_conn,
        session_id=session,
        kind=uploads.KIND_SCORE,
        filename="limit_up.pyz",
        stream=io.BytesIO(pyz.read_bytes()),
    )
    created = tasks.create_upgrade_task(
        control_conn, operator_id="admin_demo", score_session_id=session
    )
    workflow.append_log(
        control_conn,
        created.task_id,
        level="INFO",
        event_type="note",
        message="人工备注",
    )
    response = _client(control_conn).get(f"/admin/scoring/tasks/{created.task_id}")
    assert response.status_code == 200
    payload = response.json()
    assert payload["operation"] == "upgrade"
    assert len(payload["steps"]) == 12
    assert payload["steps"][0]["step_name"] == "prepare_upload"
    assert any(log["event_type"] == "note" for log in payload["logs"])
    assert payload["logs"][-1]["message"] == "人工备注"


def test_task_detail_404(control_conn):
    response = _client(control_conn).get("/admin/scoring/tasks/missing")
    assert response.status_code == 404


def test_aliases_endpoint(control_conn):
    aliases.ensure_initial_aliases(control_conn)
    response = _client(control_conn).get("/admin/scoring/aliases")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 8
    assert {a["factor_name"] for a in payload} == {
        "limit_up_time",
        "limit_up_amount",
        "limit_up_cancel",
        "limit_up_strength",
        "limit_up_jump",
        "limit_up_momentum",
        "auction_metrics_0920",
        "tw_active_order_flow_decay10m",
    }


def test_task_logs_pagination_and_level(control_conn):
    task_id = workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="admin_demo",
    )
    for index in range(5):
        workflow.append_log(
            control_conn,
            task_id,
            level="WARN" if index % 2 else "INFO",
            event_type="note",
            message=f"log-{index}",
        )
    client = _client(control_conn)
    response = client.get(f"/admin/scoring/tasks/{task_id}/logs?limit=2&offset=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 5
    assert [item["message"] for item in payload["items"]] == ["log-2", "log-3"]
    warn = client.get(f"/admin/scoring/tasks/{task_id}/logs?level=warn")
    assert warn.status_code == 200
    assert {item["level"] for item in warn.json()["items"]} == {"WARN"}
    assert (
        client.get(f"/admin/scoring/tasks/{task_id}/logs?limit=0").status_code == 400
    )


def test_runtime_endpoint_marks_active_segment_and_instances(
    control_conn, monkeypatch, tmp_path
):
    monkeypatch.delenv("QSG_SUPERVISOR_URL", raising=False)
    monkeypatch.delenv("QSG_SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    runtime_state.activate_without_candidate(
        control_conn,
        release_id="r1",
        factor_segment="qsg_factors_main_t1",
        score_segment="qsg_score_main_t1_1",
    )
    control_conn.execute(
        "INSERT INTO runtime_instances (runtime_id, task_id, release_id, role, "
        "process_type, pid, status, last_heartbeat_at, started_at) "
        "VALUES ('ri1','t1','r1','main','runner',123,'RUNNING',"
        "'2026-10-21T01:00:00.000Z','2026-10-21T00:00:00.000Z')"
    )
    control_conn.execute(
        "INSERT INTO score_segments (segment_id, task_id, release_id, role, "
        "shared_memory_name, start_seq, capacity, status) "
        "VALUES ('qsg_score_main_t1_1','t1','r1','main','qsg_score_main_t1_1',1,1024,'ACTIVE')"
    )
    payload = _client(control_conn).get("/admin/scoring/runtime").json()
    assert payload["state"]["active_score_segment"] == "qsg_score_main_t1_1"
    assert payload["instances"][0]["runtime_id"] == "ri1"
    segment = payload["segments"][0]
    assert segment["active"] is True
    assert segment["candidate"] is False
    assert segment["size_bytes"] is None  # 段文件不存在时不给 0
    assert payload["supervisor"]["available"] is False


def test_upload_and_create_task_http_contract(control_conn, tmp_path):
    """前端实际使用的字段名：上传 `score`/`factor`，建任务 `operation` + `*_upload_session_id`。"""
    pyz = build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    client = _client(control_conn)
    uploaded = client.post(
        "/admin/scoring/uploads",
        files={
            "score": (
                "limit_up.pyz",
                pyz.read_bytes(),
                "application/octet-stream",
            )
        },
    )
    assert uploaded.status_code == 201, uploaded.text
    session_id = uploaded.json()["upload_session_id"]
    created = client.post(
        "/admin/scoring/tasks",
        json={
            "operation": "upgrade",
            "score_upload_session_id": session_id,
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["operation"] == "upgrade"
    assert len(created.json()["steps"]) == 12


def test_runtime_freshness_only_for_referenced_segments(
    control_conn, monkeypatch, tmp_path
):
    """已轮转/已停链的段不再写入，不能报"新鲜度"（否则页面数字会一直涨）。"""
    monkeypatch.delenv("QSG_SUPERVISOR_URL", raising=False)
    monkeypatch.delenv("QSG_SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    runtime_state.activate_without_candidate(
        control_conn,
        release_id="r1",
        factor_segment="qsg_factors_main_t1",
        score_segment="qsg_score_main_t1_2",
    )
    for name in ("qsg_score_main_t1_1", "qsg_score_main_t1_2"):
        control_conn.execute(
            "INSERT INTO score_segments (segment_id, task_id, release_id, role, "
            "shared_memory_name, start_seq, capacity, status) "
            "VALUES (?, 't1', 'r1', 'main', ?, 1, 1024, 'ACTIVE')",
            (name, name),
        )

    payload = _client(control_conn).get("/admin/scoring/runtime").json()
    rows = {s["shared_memory_name"]: s for s in payload["segments"]}
    assert rows["qsg_score_main_t1_2"]["tracked"] is True
    assert rows["qsg_score_main_t1_1"]["tracked"] is False
    assert rows["qsg_score_main_t1_1"]["mtime_age_ms"] is None
    assert rows["qsg_score_main_t1_1"]["stale"] is None


def test_runtime_hides_deleted_segments(control_conn, monkeypatch, tmp_path):
    """已删（DELETED）的段不再出现在新鲜度列表里。"""
    monkeypatch.delenv("QSG_SUPERVISOR_URL", raising=False)
    monkeypatch.delenv("QSG_SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    runtime_state.activate_without_candidate(
        control_conn,
        release_id="r1",
        factor_segment="qsg_factors_main_t1",
        score_segment="qsg_score_main_t1_2",
    )
    for name, status in (
        ("qsg_score_main_t1_1", "DELETED"),
        ("qsg_score_main_t1_2", "ACTIVE"),
    ):
        control_conn.execute(
            "INSERT INTO score_segments (segment_id, task_id, release_id, role, "
            "shared_memory_name, start_seq, capacity, status) "
            "VALUES (?, 't1', 'r1', 'main', ?, 1, 1024, ?)",
            (name, name, status),
        )

    payload = _client(control_conn).get("/admin/scoring/runtime").json()
    names = [s["shared_memory_name"] for s in payload["segments"]]
    assert names == ["qsg_score_main_t1_2"]

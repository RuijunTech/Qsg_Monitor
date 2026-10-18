"""P2-08：创建升级/回滚任务（上传会话解析、步骤计划、API 映射）。"""

import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.schemas import TokenPayload
from app.scoring import (
    aliases,
    handlers,
    layout,
    release_builder,
    router_admin,
    tasks,
    uploads,
    workflow,
)
from app.scoring.executor import StepContext
from app.scoring.auth import require_admin
from app.scoring.contracts import FACTOR_NAMES
from fixtures.scoring.build_fixtures import build_factor_so, build_score_pyz


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _factor_session(conn, tmp_path, names=FACTOR_NAMES):
    aliases.ensure_initial_aliases(conn)
    session_id = uploads.create_session(conn, "admin_demo")
    for name in names:
        path = build_factor_so(tmp_path / f"lib{name}_signal.so", name)
        uploads.save_upload(
            conn,
            session_id=session_id,
            kind=uploads.KIND_FACTOR,
            filename=path.name,
            stream=io.BytesIO(path.read_bytes()),
        )
    return session_id


def _score_session(conn, tmp_path, mode="ok"):
    session_id = uploads.create_session(conn, "admin_demo")
    path = build_score_pyz(tmp_path / "limit_up.pyz", mode=mode)
    uploads.save_upload(
        conn,
        session_id=session_id,
        kind=uploads.KIND_SCORE,
        filename="limit_up.pyz",
        stream=io.BytesIO(path.read_bytes()),
    )
    return session_id


def test_upgrade_with_both_sessions(control_conn, tmp_path):
    fs = _factor_session(control_conn, tmp_path)
    ss = _score_session(control_conn, tmp_path)
    result = tasks.create_upgrade_task(
        control_conn,
        operator_id="admin_demo",
        factor_session_id=fs,
        score_session_id=ss,
    )
    assert result.operation == "upgrade"
    assert len(result.steps) == 12
    assert result.steps[0]["step_name"] == "prepare_upload"
    recorded = tasks.get_task_uploads(control_conn, result.task_id)
    assert recorded["factor_session_id"] == fs
    assert len(recorded["factor_files"]) == len(FACTOR_NAMES)
    assert recorded["score_file"] == "limit_up.pyz"


def test_factor_only_plan_skips_score_steps(control_conn, tmp_path):
    fs = _factor_session(control_conn, tmp_path)
    result = tasks.create_upgrade_task(
        control_conn, operator_id="admin_demo", factor_session_id=fs
    )
    skipped = {s["step_name"] for s in result.steps if s["status"] == "SKIPPED"}
    assert "validate_score" in skipped
    assert "validate_factor" not in skipped


def test_score_only_plan_skips_factor_steps(control_conn, tmp_path):
    ss = _score_session(control_conn, tmp_path)
    result = tasks.create_upgrade_task(
        control_conn, operator_id="admin_demo", score_session_id=ss
    )
    skipped = {s["step_name"] for s in result.steps if s["status"] == "SKIPPED"}
    assert "validate_factor" in skipped
    assert "validate_score" not in skipped


def test_requires_at_least_one_session(control_conn):
    with pytest.raises(tasks.TaskRequestError):
        tasks.create_upgrade_task(control_conn, operator_id="admin_demo")


def test_missing_factor_rejected(control_conn, tmp_path):
    fs = _factor_session(control_conn, tmp_path, names=FACTOR_NAMES[:-1])
    with pytest.raises(tasks.TaskRequestError) as exc:
        tasks.create_upgrade_task(
            control_conn, operator_id="admin_demo", factor_session_id=fs
        )
    assert "缺少因子文件" in str(exc.value)


def test_partial_factor_upload_uses_base_release(control_conn, tmp_path):
    aliases.ensure_initial_aliases(control_conn)
    base_files = {}
    for name in FACTOR_NAMES:
        base_files[name] = build_factor_so(
            tmp_path / f"base_lib{name}_signal.so", name
        )
    base_factor_id = "33333333-3333-4333-8333-333333333333"
    base_release_id = "44444444-4444-4444-8444-444444444444"
    base_factor = release_builder.build_factor_release(
        base_files, factor_release_id=base_factor_id
    )
    control_conn.execute(
        "INSERT INTO releases (release_id, factor_release_id, score_release_id, "
        "factor_schema_version, score_input_schema_version, score_output_schema_version, "
        "manifest_path, status, created_by) VALUES (?,?,?,?,?,?,?, 'READY', 'ops')",
        (base_release_id, base_factor.manifest.factor_release_id, "base-score", 4, 4, 1, "/x"),
    )
    control_conn.execute(
        "UPDATE runtime_state SET actual_release_id = ? WHERE singleton_id = 1",
        (base_release_id,),
    )

    changed = FACTOR_NAMES[0]
    session_id = _factor_session(control_conn, tmp_path, names=[changed])
    result = tasks.create_upgrade_task(
        control_conn, operator_id="admin_demo", factor_session_id=session_id
    )
    recorded = tasks.get_task_uploads(control_conn, result.task_id)
    assert recorded["uploaded_factor_files"] == {
        changed: f"lib{changed}_signal.so"
    }
    assert len(recorded["factor_files"]) == len(FACTOR_NAMES)

    uploaded = tasks.resolve_session_factor_uploads(control_conn, session_id)
    merged = tasks.merge_factor_files(control_conn, base_release_id, uploaded)
    assert merged[changed] == uploaded[changed]
    assert merged[FACTOR_NAMES[1]].parent == layout.release_dir(
        "factor", base_factor_id
    )


def test_build_release_merges_partial_upload_with_base(control_conn, tmp_path):
    base_files = {
        name: build_factor_so(tmp_path / f"base_{name}.so", name)
        for name in FACTOR_NAMES
    }
    factor = release_builder.build_factor_release(
        base_files, factor_release_id="55555555-5555-4555-8555-555555555555"
    )
    pyz = tmp_path / "base.pyz"
    pyz.write_bytes(b"fake-pyz")
    score = release_builder.build_score_release(
        pyz, score_release_id="66666666-6666-4666-8666-666666666666"
    )
    base = release_builder.combine_releases(
        control_conn,
        factor.manifest,
        score.manifest,
        created_by="ops",
        release_id="77777777-7777-4777-8777-777777777777",
    )
    control_conn.execute(
        "UPDATE runtime_state SET actual_release_id = ? WHERE singleton_id = 1",
        (base.release_id,),
    )

    changed = FACTOR_NAMES[0]
    session_id = _factor_session(control_conn, tmp_path, names=[changed])
    created = tasks.create_upgrade_task(
        control_conn, operator_id="admin_demo", factor_session_id=session_id
    )
    result = handlers.build_release(
        StepContext(
            conn=control_conn,
            task_id=created.task_id,
            step_name="build_release",
            attempt_no=1,
            options={},
        )
    )
    target = result["release_id"]
    row = control_conn.execute(
        "SELECT * FROM releases WHERE release_id = ?", (target,)
    ).fetchone()
    assert row is not None
    bundle = release_builder.releases.load_combined_release(row["manifest_path"])
    new_factor = release_builder.releases.load_factor_manifest(
        layout.release_dir("factor", bundle.factor_release_id)
        / release_builder.releases.FACTOR_MANIFEST_FILENAME
    )
    assert len(new_factor.factors) == len(FACTOR_NAMES)
    changed_entry = next(f for f in new_factor.factors if f.name == changed)
    uploaded_path = tasks.resolve_session_factor_uploads(control_conn, session_id)[changed]
    assert changed_entry.sha256 == release_builder.sha256_file(uploaded_path)


def test_same_factor_filename_overwrites_in_session(control_conn):
    aliases.ensure_initial_aliases(control_conn)
    session_id = uploads.create_session(control_conn, "admin_demo")
    filename = f"lib{FACTOR_NAMES[0]}_signal.so"
    for payload in (b"first", b"second"):
        uploads.save_upload(
            control_conn,
            session_id=session_id,
            kind=uploads.KIND_FACTOR,
            filename=filename,
            stream=io.BytesIO(payload),
        )
    files = tasks.resolve_session_factor_uploads(control_conn, session_id)
    assert list(files) == [FACTOR_NAMES[0]]
    assert files[FACTOR_NAMES[0]].read_bytes() == b"second"


def test_unknown_session_404(control_conn):
    with pytest.raises(tasks.SessionNotFound):
        tasks.create_upgrade_task(
            control_conn,
            operator_id="admin_demo",
            score_session_id="00000000-0000-4000-8000-000000000000",
        )


def test_second_task_conflicts(control_conn, tmp_path):
    fs = _factor_session(control_conn, tmp_path)
    tasks.create_upgrade_task(control_conn, operator_id="admin_demo", factor_session_id=fs)
    with pytest.raises(workflow.ConcurrentTaskError):
        tasks.create_upgrade_task(control_conn, operator_id="admin_demo", factor_session_id=fs)


def test_rollback_requires_existing_release(control_conn):
    with pytest.raises(tasks.TaskRequestError):
        tasks.create_rollback_task(
            control_conn, operator_id="admin_demo", target_release_id="missing"
        )


def test_rollback_creates_task(control_conn):
    control_conn.execute(
        "INSERT INTO releases (release_id, factor_release_id, score_release_id, "
        "factor_schema_version, score_input_schema_version, score_output_schema_version, "
        "manifest_path, status, created_by) VALUES ('r1','f1','s1',4,4,1,'/x','READY','ops')"
    )
    result = tasks.create_rollback_task(
        control_conn, operator_id="admin_demo", target_release_id="r1"
    )
    assert result.target_release_id == "r1"
    assert len(result.steps) == 12
    assert all(s["status"] != "SKIPPED" for s in result.steps)


def _client(conn):
    app = FastAPI()
    app.include_router(router_admin.router)
    app.dependency_overrides[router_admin.get_conn] = lambda: conn
    app.dependency_overrides[require_admin] = lambda: TokenPayload(
        user_id="admin_demo", tenant_id="tenant_demo", roles=["admin"]
    )
    return TestClient(app)


def test_api_create_upgrade(control_conn, tmp_path):
    fs = _factor_session(control_conn, tmp_path)
    ss = _score_session(control_conn, tmp_path)
    client = _client(control_conn)
    response = client.post(
        "/admin/scoring/tasks",
        json={
            "operation": "upgrade",
            "factor_upload_session_id": fs,
            "score_upload_session_id": ss,
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["operation"] == "upgrade"
    assert len(payload["steps"]) == 12

    conflict = client.post(
        "/admin/scoring/tasks",
        json={"operation": "upgrade", "factor_upload_session_id": fs},
    )
    assert conflict.status_code == 409


def test_api_errors(control_conn):
    client = _client(control_conn)
    assert client.post("/admin/scoring/tasks", json={"operation": "nope"}).status_code == 400
    assert (
        client.post(
            "/admin/scoring/tasks",
            json={"operation": "rollback", "target_release_id": "missing"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/admin/scoring/tasks",
            json={"operation": "upgrade", "score_upload_session_id": "missing"},
        ).status_code
        == 404
    )

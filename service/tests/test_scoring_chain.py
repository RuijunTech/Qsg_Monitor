"""P3-09：候选链路编排（建段 → 起因子 → 就绪 → 起 Runner → 收尾）。"""

import json
import subprocess
import sys

import pytest

from app.runner import config as runner_config
from app.scoring import layout
from app.scoring import workflow
from app.supervisor import chain
from app.supervisor.process_manager import ProcessManager

REL = "11111111-1111-4111-8111-111111111111"
TASK = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _spawn(_cmd, **kwargs):
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs
    )


def _params(tmp_path, task_id=TASK):
    runtime = tmp_path / "runtime"
    return chain.ChainParams(
        task_id=task_id,
        role="candidate",
        release_id=REL,
        factor_manifest=tmp_path / "factor-manifest.json",
        algorithm_path=tmp_path / "limit_up.pyz",
        expanded_path=tmp_path / "expanded",
        db_root=tmp_path / "mdbx",
        date="20261018",
        supervisor_url="http://127.0.0.1:9100",
        supervisor_token="test-token",
        factor_segment=f"qsg_factors_candidate_{task_id}",
        score_segment=f"qsg_score_candidate_{task_id}_1",
        score_segment_id=f"qsg_score_candidate_{task_id}_1",
        factor_flink=runtime / "segments" / f"qsg_factors_candidate_{task_id}.flink",
        score_path=runtime / "shm" / f"qsg_score_candidate_{task_id}_1",
        runner_config_path=runtime / "runner" / task_id / "runner-config.json",
        log_dir=runtime / "logs",
        factor_bin=sys.executable,
    )


@pytest.fixture
def release_row(control_conn):
    control_conn.execute(
        "INSERT INTO releases (release_id, factor_release_id, score_release_id, "
        "factor_schema_version, score_input_schema_version, score_output_schema_version, "
        "manifest_path, status, created_by) VALUES (?,'f1','s1',4,4,1,'/x','READY','ops')",
        (REL,),
    )


@pytest.fixture
def task_id(control_conn):
    return workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="ops",
    )


def test_prepare_creates_segments_and_config(control_conn, tmp_path, release_row, task_id):
    params = _params(tmp_path, task_id)
    Chain = chain.Chain(control_conn, params, spawn=_spawn)
    Chain.prepare()

    assert params.factor_flink.exists()
    assert params.factor_flink.read_text() == f"qsg_factors_candidate_{task_id}"
    assert params.score_path.exists()
    parsed = runner_config.load_config(params.runner_config_path)
    assert parsed.role == "candidate"
    assert parsed.factor_shared_memory == f"/dev/shm/qsg_factors_candidate_{task_id}"
    assert parsed.score_capacity == 65536
    row = control_conn.execute("SELECT * FROM score_segments").fetchone()
    assert row["shared_memory_name"] == f"qsg_score_candidate_{task_id}_1"
    # 幂等：再次 prepare 不覆盖已有段
    Chain.prepare()
    assert len(list(layout.segment_metadata_dir().glob("*.flink"))) == 1


def test_start_orders_factor_then_runner(control_conn, tmp_path, release_row, task_id):
    params = _params(tmp_path, task_id)
    chain_obj = chain.Chain(control_conn, params, spawn=_spawn)
    factor, runner = chain_obj.start(ready_timeout=5, ready_check=lambda: True)
    assert factor.spec.process_type == "factor"
    assert "--segment-name" in factor.spec.command
    assert params.factor_segment in factor.spec.command
    assert runner.spec.task_id == task_id
    assert runner.spec.env["QSG_SUPERVISOR_URL"] == "http://127.0.0.1:9100"
    rows = control_conn.execute("SELECT * FROM runtime_instances").fetchall()
    assert {r["process_type"] for r in rows} == {"factor", "runner"}
    assert {r["status"] for r in rows} == {"RUNNING"}

    chain_obj.stop()
    assert chain_obj.factor_process is None
    assert {r["status"] for r in control_conn.execute("SELECT * FROM runtime_instances")} == {
        "STOPPED"
    }


def test_ready_timeout_stops_factor(control_conn, tmp_path, release_row, task_id):
    params = _params(tmp_path, task_id)
    chain_obj = chain.Chain(control_conn, params, spawn=_spawn)
    with pytest.raises(chain.ChainError):
        chain_obj.start(ready_timeout=0.2, ready_check=lambda: False)
    assert control_conn.execute(
        "SELECT status FROM runtime_instances WHERE process_type='factor'"
    ).fetchone()["status"] == "STOPPED"


def test_missing_factor_bin_fails_before_creating_segments(
    control_conn, tmp_path, release_row, task_id
):
    params = _params(tmp_path, task_id)
    params.factor_bin = "/nonexistent/qsg-signal-live"
    chain_obj = chain.Chain(control_conn, params, spawn=_spawn)
    with pytest.raises(chain.ChainError, match="因子宿主不可执行"):
        chain_obj.start(ready_timeout=1)
    assert not params.factor_flink.exists()


def test_runner_config_is_valid_json(control_conn, tmp_path, release_row, task_id):
    params = _params(tmp_path, task_id)
    chain.Chain(control_conn, params, spawn=_spawn).prepare()
    data = json.loads(params.runner_config_path.read_text())
    assert data["input_schema_version"] == 4
    assert data["score_segment_id"] == params.score_segment


def test_factor_table_path_is_always_dev_shm():
    """宿主用 shm_open 建表，恒在 /dev/shm；QSG_SHM_DIR 只影响 Python 段目录。"""
    assert (
        chain.factor_table_path("qsg_factors_candidate_x")
        == "/dev/shm/qsg_factors_candidate_x"
    )
    assert (
        chain.factor_table_path("/dev/shm/qsg_factors_candidate_x")
        == "/dev/shm/qsg_factors_candidate_x"
    )

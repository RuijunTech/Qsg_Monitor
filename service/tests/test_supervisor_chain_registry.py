"""P0-1：supervisor 进程内链路注册表（D6/D10）。"""

import subprocess
import sys
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.scoring import release_builder, workflow
from app.supervisor import chain_registry
from app.supervisor.control_server import create_app

TASK = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def fake_factor_bin(tmp_path, monkeypatch):
    """可执行的假因子宿主：链路解析只校验可执行性，不起真进程。"""
    path = tmp_path / "bin" / "qsg-signal-live"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    monkeypatch.setenv("QSG_SIGNAL_LIVE_BIN", str(path))
    return path


@pytest.fixture(autouse=True)
def _env(fake_factor_bin, tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _spawn(_cmd, **kwargs):
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs
    )


@pytest.fixture
def task_id(control_conn):
    return workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="ops",
        task_id=TASK,
    )


@pytest.fixture
def release_id(control_conn, tmp_path):
    factor_files = {}
    for name in release_builder.FACTOR_NAMES:
        source = tmp_path / f"{name}.so"
        source.write_bytes(b"\x7fELF" + name.encode())
        factor_files[name] = source
    factor = release_builder.build_factor_release(factor_files)
    pyz_path = tmp_path / "limit_up.pyz"
    with zipfile.ZipFile(pyz_path, "w") as zf:
        zf.writestr("__main__.py", "def predict(rows):\n    return [{} for _ in rows]\n")
    score = release_builder.build_score_release(pyz_path)
    combined = release_builder.combine_releases(
        control_conn, factor.manifest, score.manifest, created_by="ops"
    )
    return combined.release_id


def _spec(release_id, **overrides):
    spec = {
        "task_id": TASK,
        "role": "candidate",
        "release_id": release_id,
        "date": "20261020",
        "db_root": "/tmp/mdbx",
        "supervisor_url": "http://127.0.0.1:9100",
        "supervisor_token": "test-token",
        "strategy_id": "limit_up_runner",
    }
    spec.update(overrides)
    return spec


def test_start_stop_and_idempotent(
    control_conn, release_id, task_id, fake_factor_bin
):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    status = registry.start(_spec(release_id), timeout=5)
    assert status["task_id"] == TASK
    assert status["role"] == "candidate"
    assert status["factor_segment"] == f"qsg_factors_candidate_{TASK}"
    assert status["score_segment"] == f"qsg_score_candidate_{TASK}_1"
    assert status["factor"]["running"] is True
    assert status["runner"]["running"] is True
    chain_obj = registry.chains[(TASK, "candidate")]
    assert chain_obj.params.factor_bin == str(fake_factor_bin)
    assert chain_obj.params.score_path == (
        chain_registry.segment_manager.shm_dir()
        / chain_obj.params.score_segment
    )

    # 幂等：同 task/role 再启动返回当前状态，不重复起进程
    again = registry.start(_spec(release_id), timeout=5)
    assert again["factor"]["pid"] == status["factor"]["pid"]

    stopped = registry.stop(TASK, "candidate")
    assert stopped["factor"]["running"] is False
    with pytest.raises(chain_registry.ChainNotRunning):
        registry.stop(TASK, "candidate")


def test_factor_bin_from_env(control_conn, release_id, task_id, tmp_path, monkeypatch):
    binary = tmp_path / "qsg-signal-live"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setenv("QSG_SIGNAL_LIVE_BIN", str(binary))
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    registry.start(_spec(release_id), timeout=5)
    chain_obj = registry.chains[(TASK, "candidate")]
    assert chain_obj.params.factor_bin == str(binary)
    registry.stop_all()


def test_missing_factor_bin_is_actionable(
    control_conn, release_id, monkeypatch
):
    monkeypatch.delenv("QSG_SIGNAL_LIVE_BIN", raising=False)
    monkeypatch.setattr(chain_registry.chain, "factor_bin_candidates", lambda: [])
    monkeypatch.setattr(chain_registry.chain.shutil, "which", lambda _name: None)
    registry = chain_registry.ChainRegistry(control_conn, spawn=_spawn)
    with pytest.raises(chain_registry.ChainSpecError, match="QSG_SIGNAL_LIVE_BIN"):
        registry.start(_spec(release_id), timeout=5)


def test_non_executable_factor_bin_is_rejected(
    control_conn, release_id, tmp_path
):
    binary = tmp_path / "qsg-signal-live"  # 存在但不可执行
    binary.write_text("not executable")
    registry = chain_registry.ChainRegistry(control_conn, spawn=_spawn)
    with pytest.raises(chain_registry.ChainSpecError, match="因子宿主不可执行"):
        registry.start(_spec(release_id, factor_bin=str(binary)), timeout=5)


def test_release_mismatch_rejected(control_conn, release_id, task_id):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    registry.start(_spec(release_id), timeout=5)
    with pytest.raises(chain_registry.ChainSpecError):
        registry.start(_spec("33333333-3333-4333-8333-333333333333"), timeout=5)
    registry.stop_all()


def test_http_chain_endpoints(control_conn, release_id, task_id):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    app = create_app("tok", expected_ppid=1, registry=registry)
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok"}

    created = client.post(
        "/chains/start", json={"spec": _spec(release_id), "timeout": 5}, headers=headers
    )
    assert created.status_code == 201, created.text
    assert created.json()["runner"]["running"] is True

    listed = client.get("/chains", headers=headers)
    assert len(listed.json()["chains"]) == 1

    stopped = client.post(
        "/chains/stop",
        json={"task_id": TASK, "role": "candidate"},
        headers=headers,
    )
    assert stopped.status_code == 200
    missing = client.post(
        "/chains/stop",
        json={"task_id": TASK, "role": "candidate"},
        headers=headers,
    )
    assert missing.status_code == 404


def test_invalid_spec(control_conn):
    registry = chain_registry.ChainRegistry(control_conn, spawn=_spawn)
    with pytest.raises(chain_registry.ChainSpecError):
        registry.start({"task_id": TASK, "role": "candidate"})


def test_http_stop_role_and_validate_factor(control_conn, release_id, monkeypatch):
    from app.scoring import validator

    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    app = create_app("tok", expected_ppid=1, registry=registry)
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok"}
    client.post(
        "/chains/start", json={"spec": _spec(release_id), "timeout": 5}, headers=headers
    )
    stopped = client.post("/chains/stop-role", json={"role": "candidate"}, headers=headers)
    assert stopped.json()["stopped"] == [TASK]

    monkeypatch.setattr(
        validator,
        "validate_factor_file",
        lambda path, **kwargs: validator.FactorValidation(
            ok=True,
            path=str(path),
            sha256="a" * 64,
            architecture="x86_64",
            runtime_abi_version=1,
        ),
    )
    response = client.post(
        "/validate/factor",
        json={"path": "/tmp/x.so", "sha256": "a" * 64},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_rotate_score_segment(control_conn, release_id):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    registry.start(_spec(release_id), timeout=5)
    rotated = registry.rotate_score(TASK, "candidate")
    assert rotated["score_segment"].endswith("_2")
    chain_obj = registry.chains[(TASK, "candidate")]
    assert chain_obj.params.score_segment == rotated["score_segment"]
    row = control_conn.execute(
        "SELECT candidate_score_segment FROM runtime_state WHERE singleton_id = 1"
    ).fetchone()
    assert row["candidate_score_segment"] == rotated["score_segment"]
    registry.stop_all()


def test_promote_migrates_role_without_restarting_factor(control_conn, release_id, task_id):
    """转正 = 停候选 Runner → role=main 重启；因子宿主/因子段不重启、不重建。"""
    import json

    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    started = registry.start(_spec(release_id), timeout=5)
    factor_pid = started["factor"]["pid"]
    runner_pid = started["runner"]["pid"]
    # 造段堆积：_1 已是旧段，_2 是消费者正在读的段
    registry.rotate_score(TASK, "candidate")

    promoted = registry.promote(TASK, release_id=release_id)

    assert promoted["promoted"] is True
    assert promoted["role"] == "main"
    # 因子段/因子进程不动（零重放），Runner 换角色重启并滚到干净的新段
    assert promoted["factor_segment"] == f"qsg_factors_candidate_{TASK}"
    assert promoted["factor"]["pid"] == factor_pid
    assert promoted["factor"]["running"] is True
    assert promoted["factor"]["role"] == "main"
    assert promoted["score_segment"] == f"qsg_score_main_{TASK}_3"
    assert promoted["runner"]["running"] is True
    assert promoted["runner"]["role"] == "main"
    assert promoted["runner"]["pid"] != runner_pid
    # 只回收无人引用的旧候选段，正在读的那段保留
    assert promoted["purged"] == [f"qsg_score_candidate_{TASK}_1"]

    assert (TASK, "candidate") not in registry.chains
    chain_obj = registry.chains[(TASK, "main")]
    assert chain_obj.params.role == "main"
    assert chain_obj.factor_name == f"factor_candidate_{TASK}"
    assert chain_obj.runner_name == f"runner_main_{TASK}"
    config = json.loads(chain_obj.params.runner_config_path.read_text())
    assert config["role"] == "main"
    assert config["score_shared_memory"] == promoted["score_segment"]

    # 幂等：重复转正只回报现状，不再重启 Runner
    again = registry.promote(TASK, release_id=release_id)
    assert again["promoted"] is False
    assert again["score_segment"] == promoted["score_segment"]
    assert again["runner"]["pid"] == promoted["runner"]["pid"]
    registry.stop_all()


def test_promote_rejects_unknown_task_and_release_mismatch(
    control_conn, release_id, task_id
):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    with pytest.raises(chain_registry.ChainNotRunning):
        registry.promote(TASK, release_id=release_id)

    registry.start(_spec(release_id), timeout=5)
    with pytest.raises(chain_registry.ChainSpecError, match="release"):
        registry.promote(TASK, release_id="33333333-3333-4333-8333-333333333333")
    registry.stop_all()


def test_http_promote_endpoint(control_conn, release_id, task_id):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    app = create_app("tok", expected_ppid=1, registry=registry)
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok"}
    created = client.post(
        "/chains/start", json={"spec": _spec(release_id), "timeout": 5}, headers=headers
    )
    assert created.status_code == 201, created.text

    response = client.post(
        "/chains/promote",
        json={"task_id": TASK, "release_id": release_id},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["role"] == "main"
    assert [c["role"] for c in client.get("/chains", headers=headers).json()["chains"]] == [
        "main"
    ]

    mismatch = client.post(
        "/chains/promote",
        json={"task_id": TASK, "release_id": "33333333-3333-4333-8333-333333333333"},
        headers=headers,
    )
    assert mismatch.status_code == 422
    missing = client.post(
        "/chains/promote",
        json={"task_id": "44444444-4444-4444-8444-444444444444"},
        headers=headers,
    )
    assert missing.status_code == 404
    registry.stop_all()


def test_rotate_score_keeps_only_recent_segments(
    control_conn, release_id, task_id, monkeypatch
):
    """80% 切段每 ~30s 一个 8.4MB 段：只保留最近 N 个，否则 ~0.9GB/h。"""
    monkeypatch.setenv("QSG_SCORE_SEGMENT_KEEP", "2")
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    registry.start(_spec(release_id), timeout=5)

    purged: list[str] = []
    for _ in range(3):
        purged += registry.rotate_score(TASK, "candidate")["purged"]

    assert purged == [
        f"qsg_score_candidate_{TASK}_1",
        f"qsg_score_candidate_{TASK}_2",
    ]
    remaining = sorted(
        p.name for p in chain_registry.segment_manager.shm_dir().glob(
            f"qsg_score_candidate_{TASK}_*"
        )
    )
    assert remaining == [
        f"qsg_score_candidate_{TASK}_3",
        f"qsg_score_candidate_{TASK}_4",
    ]
    row = control_conn.execute(
        "SELECT candidate_score_segment FROM runtime_state WHERE singleton_id = 1"
    ).fetchone()
    assert row["candidate_score_segment"] == f"qsg_score_candidate_{TASK}_4"
    registry.stop_all()


def test_stop_with_purge_removes_segments_and_config(
    control_conn, release_id, task_id
):
    """失败/取消收口：停链 + 删段 + 删 flink/config，不留孤儿链继续写段。"""
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    started = registry.start(_spec(release_id), timeout=5)
    chain_obj = registry.chains[(TASK, "candidate")]
    flink = chain_obj.params.factor_flink
    config = chain_obj.params.runner_config_path
    shm = chain_registry.segment_manager.shm_dir()
    factor_table = shm / started["factor_segment"]
    assert flink.exists() and config.exists() and factor_table.exists()

    stopped = registry.stop(TASK, "candidate", purge=True)

    assert stopped["factor"]["running"] is False
    assert stopped["purged"], stopped
    assert not flink.exists()
    assert not factor_table.exists()
    assert not config.exists()
    assert list(shm.glob(f"qsg_score_candidate_{TASK}_*")) == []
    rows = control_conn.execute(
        "SELECT status FROM score_segments WHERE task_id = ?", (TASK,)
    ).fetchall()
    assert rows and {row["status"] for row in rows} == {"DELETED"}


def test_http_stop_purge_flag(control_conn, release_id, task_id):
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    app = create_app("tok", expected_ppid=1, registry=registry)
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok"}
    client.post(
        "/chains/start", json={"spec": _spec(release_id), "timeout": 5}, headers=headers
    )
    response = client.post(
        "/chains/stop",
        json={"task_id": TASK, "role": "candidate", "purge": True},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["purged"]


def test_stop_purge_deletes_promoted_factor_segment(control_conn, release_id, task_id):
    """转正后因子段仍叫 _candidate_，purge 必须按实际段名补删，不能漏。"""
    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    started = registry.start(_spec(release_id), timeout=5)
    registry.promote(TASK)
    chain_obj = registry.chains[(TASK, "main")]
    factor = chain_obj.params.factor_segment
    assert factor.startswith("qsg_factors_candidate_")
    assert (chain_registry.segment_manager.shm_dir() / factor).exists()

    stopped = registry.stop(TASK, "main", purge=True)

    assert factor in stopped["purged"]
    assert not (chain_registry.segment_manager.shm_dir() / factor).exists()


def test_stop_purge_never_deletes_active_successful_segments(
    control_conn, release_id, task_id
):
    """purge 是失败/取消收口工具，不能把切换成功的现役段删掉。"""
    from app.scoring import runtime_state

    registry = chain_registry.ChainRegistry(
        control_conn, spawn=_spawn, ready_check=lambda: True
    )
    started = registry.start(_spec(release_id), timeout=5)
    promoted = registry.promote(TASK)
    runtime_state.activate(
        control_conn,
        release_id=release_id,
        factor_segment=promoted["factor_segment"],
        score_segment=promoted["score_segment"],
        task_id=TASK,
    )

    stopped = registry.stop(TASK, "main", purge=True)

    assert stopped["purged"] == []
    assert (
        chain_registry.segment_manager.shm_dir() / promoted["score_segment"]
    ).exists()

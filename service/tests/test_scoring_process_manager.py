"""P3-03：受管进程（启动/重复/停止/回收/就绪/落库）。"""

import struct
import sys
import time

import pytest

from app.supervisor import segment_manager as sm
from app.supervisor.process_manager import (
    ProcessError,
    ProcessManager,
    ProcessSpec,
    factor_flink_ready,
    factor_segment_ready,
)

REL = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _spec(tmp_path, name="factor_main_t1", code="import time; time.sleep(30)", **kwargs):
    cmd = (sys.executable, "-c", code)
    return ProcessSpec(
        name=name,
        release_id=REL,
        role="main",
        command=cmd,
        log_path=tmp_path / "logs" / f"{name}.log",
        process_type="factor",
        **kwargs,
    )


def test_start_health_and_stop(tmp_path, control_conn):
    manager = ProcessManager(control_conn)
    managed = manager.start(_spec(tmp_path))
    assert manager.is_running("factor_main_t1")
    health = manager.health("factor_main_t1")
    assert health["running"] is True
    assert health["pid"] == managed.pid
    rows = control_conn.execute("SELECT * FROM runtime_instances").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "RUNNING"
    assert rows[0]["pid"] == managed.pid
    assert manager.stop("factor_main_t1") is True
    assert manager.is_running("factor_main_t1") is False
    row = control_conn.execute("SELECT * FROM runtime_instances").fetchone()
    assert row["status"] == "STOPPED"
    assert row["stopped_at"]
    assert manager.stop("factor_main_t1") is False


def test_duplicate_start_refused(tmp_path):
    manager = ProcessManager()
    manager.start(_spec(tmp_path))
    with pytest.raises(ProcessError):
        manager.start(_spec(tmp_path))
    manager.stop_all()
    manager.start(_spec(tmp_path))
    manager.stop_all()


def test_crash_reaped(tmp_path, control_conn):
    manager = ProcessManager(control_conn, poll_interval=0.01)
    manager.start(_spec(tmp_path, code="import sys; sys.exit(3)"))
    changes = []
    for _ in range(100):
        changes = manager.reap()
        if changes:
            break
        time.sleep(0.01)
    assert changes and changes[0]["exit_code"] == 3
    assert changes[0]["status"] == "CRASHED"
    row = control_conn.execute("SELECT status FROM runtime_instances").fetchone()
    assert row["status"] == "CRASHED"


def test_restart(tmp_path):
    manager = ProcessManager()
    first = manager.start(_spec(tmp_path))
    second = manager.restart("factor_main_t1")
    assert second.pid != first.pid
    assert manager.is_running("factor_main_t1")
    manager.stop_all()


def test_stop_unknown_is_false():
    assert ProcessManager().stop("nope") is False


def test_unknown_health():
    assert ProcessManager().health("nope")["registered"] is False


def test_wait_ready_segment(tmp_path):
    manager = ProcessManager(poll_interval=0.01)
    manager.start(_spec(tmp_path))
    seg = sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=1600)
    assert manager.wait_ready(
        "factor_main_t1", timeout=2, check=lambda: factor_segment_ready(seg.path)
    ) is False  # 还没写槽位
    # 模拟写端写入槽位 0 的 ver
    with seg.path.open("r+b") as fh:
        fh.seek(16)
        fh.write((2).to_bytes(8, "little"))
    assert manager.wait_ready(
        "factor_main_t1", timeout=2, check=lambda: factor_segment_ready(seg.path)
    ) is True
    manager.stop_all()


def test_wait_ready_returns_false_on_exit(tmp_path):
    manager = ProcessManager(poll_interval=0.01)
    managed = manager.start(_spec(tmp_path, code="import sys; sys.exit(1)"))
    for _ in range(200):
        if managed.popen.poll() is not None:
            break
        time.sleep(0.01)
    assert managed.popen.poll() is not None
    assert manager.wait_ready("factor_main_t1", timeout=2) is False


def test_factor_segment_ready_checks_header(tmp_path):
    seg = sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=1600)
    assert factor_segment_ready(seg.path) is False
    with seg.path.open("r+b") as fh:
        fh.seek(0)
        fh.write(struct.pack("<IIII", 0xDEADBEEF, 1, 4, 1600))
    assert factor_segment_ready(seg.path) is False
    assert factor_segment_ready(tmp_path / "missing") is False


def test_factor_flink_ready_follows_pointer(tmp_path):
    shm = tmp_path / "shm"
    seg = sm.create_factor_segment(role="main", task_id="t9", slot_count=4, slot_size=1600)
    flink = tmp_path / "segments" / f"{seg.name}.flink"
    flink.parent.mkdir(parents=True, exist_ok=True)
    # 宿主写 flink 时带前导 `/`；段文件固定落在 /dev/shm（测试换成 tmp 目录）
    flink.write_text("/" + seg.name, encoding="utf-8")
    assert factor_flink_ready(flink, shm_root=shm) is False  # 表头合法但无槽位
    with seg.path.open("r+b") as fh:
        fh.seek(16)
        fh.write((2).to_bytes(8, "little"))
    assert factor_flink_ready(flink, shm_root=shm) is True
    # 段文件不存在 / flink 不存在 / 内容为空
    flink.write_text("qsg_factors_main_missing", encoding="utf-8")
    assert factor_flink_ready(flink, shm_root=shm) is False
    assert factor_flink_ready(tmp_path / "missing.flink", shm_root=shm) is False
    flink.write_text("", encoding="utf-8")
    assert factor_flink_ready(flink, shm_root=shm) is False


def test_list_and_stop_all(tmp_path):
    manager = ProcessManager()
    manager.start(_spec(tmp_path, name="a"))
    manager.start(_spec(tmp_path, name="b"))
    assert manager.list() == ["a", "b"]
    assert sorted(manager.stop_all()) == ["a", "b"]

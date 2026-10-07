"""signal_ingest 测试：既有游标重置逻辑 + 新增因子链路（命令构造/就绪/重启/独立降级）。"""

import asyncio
import os
import time

import pytest

import app.quote.signal_ingest as sig_mod
from app.quote.signal_ingest import SignalIngestManager

# ── 既有：游标重置 ─────────────────────────────────────────────


@pytest.fixture
def cursor_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sig_mod, "QUOTE_INGEST_CURSOR_DIR", str(tmp_path))
    return tmp_path


def test_resolve_start_replay_always_1(cursor_dir):
    mgr = SignalIngestManager()
    assert mgr._resolve_start("replay", "20260914") == 1


def test_resolve_start_live_no_cursor_returns_1(cursor_dir):
    mgr = SignalIngestManager()
    assert mgr._resolve_start("live", "20260914") == 1


def test_resolve_start_live_reads_cursor(cursor_dir):
    (cursor_dir / "20260914.txt").write_text("21650235")
    mgr = SignalIngestManager()
    assert mgr._resolve_start("live", "20260914") == 21650235


def test_start_resets_reader_cursor_when_replay(monkeypatch):
    """从头重放（start<=1）时，调用 shm_reader.reset_cursor。"""
    mgr = SignalIngestManager()
    reset_called = []

    class FakeReader:
        def reset_cursor(self):
            reset_called.append(True)

    mgr._reader = FakeReader()

    # 直接测核心判断逻辑：start<=1 时重置
    start = mgr._resolve_start("replay", "20260914")
    if start <= 1:
        mgr._reader.reset_cursor()
    assert reset_called == [True]


def test_start_does_not_reset_when_resume(monkeypatch, cursor_dir):
    """断点续传（start>1）时，不重置游标。"""
    (cursor_dir / "20260914.txt").write_text("21650235")
    mgr = SignalIngestManager()
    reset_called = []

    class FakeReader:
        def reset_cursor(self):
            reset_called.append(True)

    mgr._reader = FakeReader()

    start = mgr._resolve_start("live", "20260914")
    if start <= 1:
        mgr._reader.reset_cursor()
    assert reset_called == []


# ── 新增：因子链路命令构造 / 就绪检查 ──────────────────────────


def _patch_factor_paths(monkeypatch, host="/x/qsg-signal-live", mid="/x/market-ingest"):
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_BIN", host)
    monkeypatch.setattr(sig_mod, "QSG_MARKET_INGEST_BIN", mid)
    monkeypatch.setattr(sig_mod, "QSG_FACTOR_SEGMENT", "/dev/shm/qsg_factors")
    monkeypatch.setattr(sig_mod, "QSG_FACTOR_FLUSH_MS", 2000)
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SYMBOLS", "")
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_NO_CLOSE_CHECK", False)


def test_build_factor_cmd_live(monkeypatch):
    _patch_factor_paths(monkeypatch)
    mgr = SignalIngestManager()
    mgr._date = "20260909"
    mgr._factor_signals = ["/x/a.so", "/x/b.so"]
    cmd = mgr._build_factor_cmd("live")
    assert cmd[0] == "/x/qsg-signal-live"
    assert ["--db-root", sig_mod.MDBX_ROOT] == cmd[1:3]
    assert "--market-ingest" in cmd and "/x/market-ingest" in cmd
    assert cmd[cmd.index("--segment") + 1] == "/dev/shm/qsg_factors"
    assert cmd[cmd.index("--flush-interval-ms") + 1] == "2000"
    assert cmd.count("--signal") == 2
    assert "--catchup" not in cmd
    assert "--symbols" not in cmd


def test_build_factor_cmd_replay_and_symbols(monkeypatch):
    _patch_factor_paths(monkeypatch)
    mgr = SignalIngestManager()
    mgr._date = "20260909"
    mgr._factor_signals = ["/x/a.so"]
    assert "--catchup" in mgr._build_factor_cmd("replay")

    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SYMBOLS", "600000,000001")
    cmd = mgr._build_factor_cmd("live")
    assert cmd[-2:] == ["--symbols", "600000,000001"]


def test_factor_binary_ready(tmp_path, monkeypatch):
    host = tmp_path / "qsg-signal-live"
    mid = tmp_path / "market-ingest"
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_BIN", str(host))
    monkeypatch.setattr(sig_mod, "QSG_MARKET_INGEST_BIN", str(mid))
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SIGNALS", "/x/a.so")
    assert not SignalIngestManager._factor_binary_ready()

    host.write_text("#!/bin/sh\n")
    host.chmod(0o755)
    assert not SignalIngestManager._factor_binary_ready(), "还缺 market-ingest"

    mid.write_text("#!/bin/sh\n")
    mid.chmod(0o755)
    assert SignalIngestManager._factor_binary_ready()

    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SIGNALS", "")
    assert not SignalIngestManager._factor_binary_ready(), "信号列表为空应不就绪"


def test_reset_segment_removes_flink_and_shm(tmp_path):
    unique = f"/qsg_test_reset_{os.getpid()}"
    shm_path = "/dev/shm/" + unique.lstrip("/")
    with open(shm_path, "w") as f:
        f.write("x")
    flink = tmp_path / "flink"
    flink.write_text(unique)

    SignalIngestManager._reset_segment(str(flink))

    assert not flink.exists()
    assert not os.path.exists(shm_path)


def test_build_factor_cmd_no_close_check(monkeypatch):
    _patch_factor_paths(monkeypatch)
    mgr = SignalIngestManager()
    mgr._date = "20260909"
    mgr._factor_signals = ["/x/a.so"]
    assert "--no-close-check" not in mgr._build_factor_cmd("live")
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_NO_CLOSE_CHECK", True)
    assert "--no-close-check" in mgr._build_factor_cmd("live")


# ── 新增：宿主崩溃自动重启（退避 + 上限）───────────────────────


class _FakeProc:
    def __init__(self, returncode=1):
        self.returncode = returncode


class _FakeReader:
    def close(self):
        pass

    def reset_cursor(self):
        pass


@pytest.mark.asyncio
async def test_factor_normal_exit_not_restarted(monkeypatch):
    """rc==0（正常收盘/EOF）不重启也不降级。"""
    mgr = SignalIngestManager()
    mgr._factor_proc = _FakeProc(returncode=0)
    mgr._factor_reader = _FakeReader()
    spawned: list[str] = []

    async def fake_spawn(mode):
        spawned.append(mode)

    monkeypatch.setattr(mgr, "_spawn_factor", fake_spawn)
    await mgr._maybe_restart_factor()
    assert spawned == []
    assert mgr._factor_closed is True
    assert mgr._factor_degraded == ""


@pytest.mark.asyncio
async def test_factor_restart_backoff_then_limit(monkeypatch):
    mgr = SignalIngestManager()
    mgr._factor_proc = _FakeProc()
    mgr._factor_reader = _FakeReader()
    spawned: list[str] = []

    async def fake_spawn(mode):
        spawned.append(mode)

    async def fake_wait_open(*_a, **_k):
        return None

    monkeypatch.setattr(mgr, "_spawn_factor", fake_spawn)
    monkeypatch.setattr(mgr, "_wait_open", fake_wait_open)
    monkeypatch.setattr(sig_mod.SignalIngestManager, "_reset_segment", staticmethod(lambda seg: None))

    await mgr._maybe_restart_factor()
    assert spawned == ["live"]
    assert len(mgr._factor_restarts) == 1
    assert mgr._factor_next_retry > time.monotonic() - 1

    # 未到 next_retry → 不重复 spawn
    mgr._factor_proc = _FakeProc()
    await mgr._maybe_restart_factor()
    assert len(spawned) == 1

    # 窗口内达到上限 → 降级且不再 spawn
    mgr._factor_restarts = [time.monotonic()] * sig_mod._FACTOR_RESTART_MAX
    mgr._factor_next_retry = 0.0
    await mgr._maybe_restart_factor()
    assert "重启超限" in mgr._factor_degraded
    assert len(spawned) == 1


# ── 新增：两条链路独立降级 ────────────────────────────────────


@pytest.mark.asyncio
async def test_start_degrades_independently(monkeypatch):
    """链路一不可用、链路二可用 → 因子链路照常启动，只置链路一 degraded。"""
    mgr = SignalIngestManager()
    monkeypatch.setattr(sig_mod.SignalIngestManager, "_binary_ready", staticmethod(lambda: False))
    monkeypatch.setattr(sig_mod.SignalIngestManager, "_factor_binary_ready", staticmethod(lambda: True))
    monkeypatch.setattr(sig_mod.SignalIngestManager, "_reset_segment", staticmethod(lambda seg: None))

    spawned: list[str] = []

    async def fake_spawn(mode):
        spawned.append(mode)

    async def fake_poll():
        while mgr._active:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(mgr, "_spawn_factor", fake_spawn)
    monkeypatch.setattr(mgr, "_poll_loop", fake_poll)
    mgr._reader = _FakeReader()
    mgr._factor_reader = _FakeReader()

    await mgr.start("live", "20260909")
    assert spawned == ["live"]
    assert mgr._degraded, "链路一应降级"
    assert not mgr._factor_degraded, "链路二不应降级"
    assert mgr._active and mgr._poll_task is not None
    await mgr.stop()
    assert not mgr._active


@pytest.mark.asyncio
async def test_start_both_unavailable_no_poll(monkeypatch):
    mgr = SignalIngestManager()
    monkeypatch.setattr(sig_mod.SignalIngestManager, "_binary_ready", staticmethod(lambda: False))
    monkeypatch.setattr(sig_mod.SignalIngestManager, "_factor_binary_ready", staticmethod(lambda: False))
    await mgr.start("live", "20260909")
    assert mgr._degraded and mgr._factor_degraded
    assert mgr._poll_task is None and not mgr._active

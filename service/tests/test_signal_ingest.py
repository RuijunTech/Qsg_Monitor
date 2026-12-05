"""Tests for signal subprocess management and board snapshot polling."""

from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

import app.quote.signal_ingest as sig_mod
from app.quote.signal_ingest import SignalIngestManager


def _patch_factor_paths(monkeypatch):
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_BIN", "/x/qsg-signal-live")
    monkeypatch.setattr(sig_mod, "QSG_FACTOR_SEGMENT", "/dev/shm/qsg_factors")
    monkeypatch.setattr(sig_mod, "QSG_FACTOR_FLUSH_MS", 2000)
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_WATCHDOG_MB", 4096)
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SYMBOLS", "")
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_NO_CLOSE_CHECK", False)


def test_build_factor_cmd_live(monkeypatch):
    _patch_factor_paths(monkeypatch)
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._factor_signals = ["/x/a.so", "/x/b.so"]

    command = manager._build_factor_cmd("live")

    assert command[0] == "/x/qsg-signal-live"
    assert ["--db-root", sig_mod.MDBX_ROOT] == command[1:3]
    # 单进程合并：不再有 --market-ingest；新增看门狗阈值
    assert "--market-ingest" not in command
    assert command[command.index("--watchdog-anon-mb") + 1] == "4096"
    assert command[command.index("--segment") + 1] == "/dev/shm/qsg_factors"
    assert command[command.index("--flush-interval-ms") + 1] == "2000"
    assert command.count("--signal") == 2
    assert "--catchup" not in command


def test_build_factor_cmd_replay_and_symbols(monkeypatch):
    _patch_factor_paths(monkeypatch)
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._factor_signals = ["/x/a.so"]
    assert "--catchup" in manager._build_factor_cmd("replay")

    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SYMBOLS", "600000,000001")
    assert manager._build_factor_cmd("live")[-2:] == ["--symbols", "600000,000001"]


def test_build_factor_cmd_replay_uses_speed_without_start_offsets(monkeypatch):
    """回放：配速归 Python（宿主不传 --speed），且不能用 live 的续跑起点。"""
    _patch_factor_paths(monkeypatch)
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_START_TICK", "23181612")
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_START_ORDER", "418319589")
    monkeypatch.setattr(sig_mod, "QSG_REPLAY_START_RECV_IDX", "")
    monkeypatch.setattr(sig_mod, "QSG_REPLAY_START_ORDER_RECV_IDX", "")
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._factor_signals = ["/x/a.so"]
    manager._speed = 1.0

    # 见 docs/plan_merge_quote_live_into_host.md 决策 4：回放宿主不配速，
    # 由 MdbxReplaySource._pace 控制（否则双重配速，10x 只跑到 5x）。
    replay = manager._build_factor_cmd("replay")
    assert "--speed" not in replay
    assert "--start-tick" not in replay
    assert "--start-order" not in replay

    # live 续跑仍透传起始位置
    live = manager._build_factor_cmd("live")
    assert live[live.index("--start-tick") + 1] == "23181612"
    assert live[live.index("--start-order") + 1] == "418319589"


def test_replay_start_offsets_apply_to_both_chains(monkeypatch):
    """QSG_REPLAY_START_* 只作用于 replay：跳段回放（如 09:15）两条链一致。"""
    _patch_factor_paths(monkeypatch)
    monkeypatch.setattr(sig_mod, "QSG_REPLAY_START_RECV_IDX", "98627")
    monkeypatch.setattr(sig_mod, "QSG_REPLAY_START_ORDER_RECV_IDX", "1770000")
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._factor_signals = ["/x/a.so"]
    manager._speed = 1.0

    factor = manager._build_factor_cmd("replay")
    assert factor[factor.index("--start-tick") + 1] == "98627"
    assert factor[factor.index("--start-order") + 1] == "1770000"
    assert "--start-tick" not in manager._build_factor_cmd("live")


def test_factor_binary_ready(tmp_path, monkeypatch):
    host = tmp_path / "qsg-signal-live"
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_BIN", str(host))
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_SIGNALS", "/x/a.so")

    assert not SignalIngestManager._factor_binary_ready()
    host.write_text("#!/bin/sh\n")
    host.chmod(0o755)
    assert SignalIngestManager._factor_binary_ready()


@pytest.mark.skipif(sys.platform == "win32", reason="requires Linux /dev/shm")
def test_reset_segment_removes_flink_and_shm(tmp_path):
    unique = f"/qsg_test_reset_{os.getpid()}"
    shm_path = "/dev/shm/" + unique.lstrip("/")
    with open(shm_path, "w") as handle:
        handle.write("x")
    flink = tmp_path / "flink"
    flink.write_text(unique)

    SignalIngestManager._reset_segment(str(flink))

    assert not flink.exists()
    assert not os.path.exists(shm_path)


class _FakeProc:
    def __init__(self, returncode=1):
        self.returncode = returncode


@pytest.mark.asyncio
async def test_factor_normal_exit_is_not_restarted(monkeypatch):
    manager = SignalIngestManager()
    manager._factor_proc = _FakeProc(returncode=0)
    spawned = []

    async def fake_spawn(mode):
        spawned.append(mode)

    monkeypatch.setattr(manager, "_spawn_factor", fake_spawn)
    await manager._maybe_restart_factor()

    assert spawned == []
    assert manager.factor_closed
    assert not manager.factor_degraded


@pytest.mark.asyncio
async def test_factor_restart_backoff_then_limit(monkeypatch):
    manager = SignalIngestManager()
    manager._factor_proc = _FakeProc()
    spawned = []

    async def fake_spawn(mode):
        spawned.append(mode)

    monkeypatch.setattr(manager, "_spawn_factor", fake_spawn)
    monkeypatch.setattr(
        sig_mod.SignalIngestManager,
        "_reset_segment",
        staticmethod(lambda segment: None),
    )

    await manager._maybe_restart_factor()
    assert spawned == ["live"]

    manager._factor_proc = _FakeProc()
    await manager._maybe_restart_factor()
    assert len(spawned) == 1

    manager._factor_proc = _FakeProc()
    manager._factor_restarts = [time.monotonic()] * sig_mod._FACTOR_RESTART_MAX
    manager._factor_next_retry = 0.0
    await manager._maybe_restart_factor()
    assert "重启超限" in manager.factor_degraded


def test_primary_factor_chain_can_be_disabled(monkeypatch):
    """QSG_SIGNAL_LIVE_PRIMARY=0：主链不 spawn、不算降级（生产只跑第二链）。"""
    _patch_factor_paths(monkeypatch)
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_PRIMARY", False)
    manager = SignalIngestManager()
    assert manager._factor_binary_ready() is False

    # 关闭时起链路：主链跳过，`_factor_degraded` 保持空（不误报降级）
    manager._factor_signals = ["/x/a.so"]
    manager._factor_live = False
    monkeypatch.setattr(manager, "_spawn_factor", _boom)
    monkeypatch.setattr(manager, "_spawn_factor_live", _boom)
    asyncio.run(manager._launch("live", "20260909", 0.0))
    assert manager._factor_degraded == ""


async def _boom(*_a, **_k):
    raise AssertionError("不应被调用")


@pytest.mark.asyncio
async def test_poll_loop_restarts_chains_then_updates_board(monkeypatch):
    """心跳只做三件事：主链存活检查 → 第二链存活检查 → 看板快照推进。

    进程内打分（链路三）已下线：因子段不再由 Python 读回，打分由 Runner 负责。
    """
    manager = SignalIngestManager()
    order = []

    async def restart():
        order.append("restart")

    async def restart_live():
        order.append("restart_live")

    async def board():
        order.append("board")
        manager._active = False

    monkeypatch.setattr(manager, "_maybe_restart_factor", restart)
    monkeypatch.setattr(manager, "_maybe_restart_factor_live", restart_live)
    monkeypatch.setattr(manager, "_update_board_snapshots", board)
    manager._active = True

    await manager._poll_loop()

    assert order == ["restart", "restart_live", "board"]

"""Tests for signal subprocess management and in-process scoring."""

from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

import app.quote.signal_ingest as sig_mod
from app.quote.signal_ingest import SignalIngestManager


@pytest.fixture
def cursor_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sig_mod, "QUOTE_INGEST_CURSOR_DIR", str(tmp_path))
    return tmp_path


def test_resolve_start_replay_always_1(cursor_dir):
    assert SignalIngestManager()._resolve_start("replay", "20260914") == 1


def test_resolve_start_live_reads_cursor(cursor_dir):
    (cursor_dir / "20260914.txt").write_text("21650235")
    assert SignalIngestManager()._resolve_start("live", "20260914") == 21650235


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
    """回放：按请求倍速配速，且不能用 live 的续跑起点（否则跳过上午）。"""
    _patch_factor_paths(monkeypatch)
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_START_TICK", "23181612")
    monkeypatch.setattr(sig_mod, "QSG_SIGNAL_LIVE_START_ORDER", "418319589")
    monkeypatch.setattr(sig_mod, "QSG_REPLAY_START_RECV_IDX", "")
    monkeypatch.setattr(sig_mod, "QSG_REPLAY_START_ORDER_RECV_IDX", "")
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._factor_signals = ["/x/a.so"]
    manager._speed = 1.0

    replay = manager._build_factor_cmd("replay")
    assert replay[replay.index("--speed") + 1] == "1.0"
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

    quote = manager._build_cmd("replay", "20260909", speed=1.0)
    assert quote[quote.index("--start") + 1] == "98627"
    assert quote[quote.index("--speed") + 1] == "1.0"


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


class _FakeReader:
    def close(self):
        return None

    def reset_cursor(self):
        return None


@pytest.mark.asyncio
async def test_factor_normal_exit_is_not_restarted(monkeypatch):
    manager = SignalIngestManager()
    manager._factor_proc = _FakeProc(returncode=0)
    manager._factor_reader = _FakeReader()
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
    manager._factor_reader = _FakeReader()
    spawned = []

    async def fake_spawn(mode):
        spawned.append(mode)

    async def fake_wait_open(*args, **kwargs):
        return None

    monkeypatch.setattr(manager, "_spawn_factor", fake_spawn)
    monkeypatch.setattr(manager, "_wait_open", fake_wait_open)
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


def test_score_ready_checks_local_model(monkeypatch, tmp_path):
    model_dir = tmp_path / "model"
    monkeypatch.setattr(sig_mod, "QSG_SCORE_ENABLED", True)
    monkeypatch.setattr(sig_mod, "QSG_SCORE_MODEL_DIR", str(model_dir))
    assert not SignalIngestManager._score_ready()

    model_dir.mkdir()
    (model_dir / "manifest.json").write_text("{}", encoding="utf-8")
    assert SignalIngestManager._score_ready()

    monkeypatch.setattr(sig_mod, "QSG_SCORE_ENABLED", False)
    assert not SignalIngestManager._score_ready()


@pytest.mark.asyncio
async def test_start_clears_factor_store_even_when_factor_host_missing(monkeypatch):
    manager = SignalIngestManager()
    monkeypatch.setattr(
        sig_mod.SignalIngestManager, "_binary_ready", staticmethod(lambda: False)
    )
    monkeypatch.setattr(
        sig_mod.SignalIngestManager,
        "_factor_binary_ready",
        staticmethod(lambda: False),
    )
    monkeypatch.setattr(
        sig_mod.SignalIngestManager, "_score_ready", staticmethod(lambda: False)
    )
    cleared = []
    monkeypatch.setattr(sig_mod, "clear_factors", lambda: cleared.append(True))

    await manager.start("live", "20260909")

    assert cleared == [True]
    assert manager.degraded
    assert manager.factor_degraded
    assert manager.score_degraded
    assert not manager._active


@pytest.mark.asyncio
async def test_start_enables_engine_and_preloads(monkeypatch, tmp_path):
    manager = SignalIngestManager()
    monkeypatch.setattr(
        sig_mod.SignalIngestManager, "_binary_ready", staticmethod(lambda: False)
    )
    monkeypatch.setattr(
        sig_mod.SignalIngestManager,
        "_factor_binary_ready",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(
        sig_mod.SignalIngestManager, "_score_ready", staticmethod(lambda: True)
    )
    monkeypatch.setattr(
        sig_mod.SignalIngestManager,
        "_reset_segment",
        staticmethod(lambda segment: None),
    )

    class FakeEngine:
        repository = object()

        def __init__(self):
            self.preloaded = False

        def preload(self):
            self.preloaded = True

    engine = FakeEngine()
    monkeypatch.setattr(
        sig_mod,
        "build_default_score_engine",
        lambda model_dir, db_path: engine,
    )

    async def fake_load():
        await asyncio.to_thread(engine.preload)
        manager._score_model_ready = True

    monkeypatch.setattr(manager, "_load_score_model", fake_load)
    spawned = []

    async def fake_spawn_factor(mode):
        spawned.append(mode)

    async def fake_poll():
        while manager._active:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(manager, "_spawn_factor", fake_spawn_factor)
    monkeypatch.setattr(manager, "_poll_loop", fake_poll)
    manager._reader = _FakeReader()
    manager._factor_reader = _FakeReader()

    # 当日 MDBX 门闩：把根目录指到已就绪的临时库 + 快速轮询，
    # 断言「门闩打开后 spawn 因子宿主」（决定 2/3）。链路三不等门闩。
    day = tmp_path / "20260909"
    day.mkdir(parents=True, exist_ok=True)
    (day / "mdbx.dat").touch()
    import app.quote.gate as gate_mod
    from app.quote.gate import MdbxDataGate

    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)
    monkeypatch.setattr(sig_mod, "mdbx_gate", MdbxDataGate())
    monkeypatch.setattr(
        sig_mod.trade_calendar, "resolve_trade_date", lambda strict=True: "20260909"
    )

    await manager.start("live", "20260909")
    assert manager._startup_task is not None
    await asyncio.wait_for(manager._startup_task, 5)
    await asyncio.sleep(0.01)

    assert spawned == ["live"]
    assert manager._score_engine is engine
    assert manager.score_running
    assert manager._score_model_ready
    assert engine.preloaded
    assert not manager.score_degraded

    await manager.stop()
    assert manager._score_engine is None
    assert not manager._score_model_ready


@pytest.mark.asyncio
async def test_model_preload_failure_degrades_only_score():
    manager = SignalIngestManager()

    class FakeEngine:
        repository = None

        def preload(self):
            raise RuntimeError("xgboost unavailable")

    manager._score_engine = FakeEngine()
    await manager._load_score_model()

    assert not manager._score_model_ready
    assert "模型加载失败" in manager.score_degraded
    assert manager._score_failed_count == 1
    assert manager._score_model_error == "xgboost unavailable"


class _RunScoreEngine:
    def __init__(self, result):
        self.repository = self
        self.calls = 0
        self.result = result

    def board_pool(self, trade_date):
        assert trade_date == "20260909"
        return {"X.SZ"}

    def run_cycle(self, frames, trade_date, *, pool):
        self.calls += 1
        assert frames == [{"name": "a", "symbol": "X.SZ"}]
        assert trade_date == "20260909"
        assert pool == {"X.SZ"}
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.mark.asyncio
async def test_run_score_uses_factor_store_and_skips_unchanged(monkeypatch):
    from app.score.types import ScoreCycleResult

    engine = _RunScoreEngine(ScoreCycleResult(1, 0, 1, (), 1.0))
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._score_engine = engine
    manager._score_model_ready = True
    manager._factor_reader = type("R", (), {"signature": lambda self: 17})()
    manager._score_last_run = -999.0
    manager._factor_sync_ok = True
    monkeypatch.setattr(sig_mod, "QSG_SCORE_INTERVAL", 0.0)
    monkeypatch.setattr(
        sig_mod,
        "factors_snapshot",
        lambda: ([{"name": "a", "symbol": "X.SZ"}], 1),
    )

    await manager._run_score()
    assert engine.calls == 1
    assert manager._score_signature == 17
    assert manager._score_pool == {"X.SZ"}
    assert manager._score_factor_generation == 1
    assert not manager.score_degraded

    manager._score_last_run = -999.0
    await manager._run_score()
    assert engine.calls == 1


@pytest.mark.asyncio
async def test_run_score_retries_after_failure_when_inputs_unchanged(monkeypatch):
    from app.score.types import ScoreCycleResult

    engine = _RunScoreEngine(RuntimeError("predict failed"))
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._score_engine = engine
    manager._score_model_ready = True
    manager._factor_reader = type("R", (), {"signature": lambda self: 17})()
    manager._score_last_run = -999.0
    manager._factor_sync_ok = True
    monkeypatch.setattr(sig_mod, "QSG_SCORE_INTERVAL", 0.0)
    monkeypatch.setattr(
        sig_mod,
        "factors_snapshot",
        lambda: ([{"name": "a", "symbol": "X.SZ"}], 1),
    )

    await manager._run_score()
    assert engine.calls == 1
    assert "进程内打分失败" in manager.score_degraded
    assert manager._score_failed_count == 1

    manager._score_last_run = -999.0
    engine.result = ScoreCycleResult(1, 0, 1, (), 1.0)
    await manager._run_score()
    assert engine.calls == 2
    assert manager._score_failed_count == 0
    assert not manager.score_degraded


@pytest.mark.asyncio
async def test_run_score_skips_when_factor_sync_failed():
    from app.score.types import ScoreCycleResult

    engine = _RunScoreEngine(ScoreCycleResult(1, 0, 1, (), 1.0))
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._score_engine = engine
    manager._score_model_ready = True
    manager._factor_sync_ok = False
    manager._score_last_run = -999.0

    await manager._run_score()

    assert engine.calls == 0


@pytest.mark.asyncio
async def test_run_score_retries_when_factor_generation_changes(monkeypatch):
    from app.score.types import ScoreCycleResult

    engine = _RunScoreEngine(ScoreCycleResult(1, 0, 1, (), 1.0))
    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._score_engine = engine
    manager._score_model_ready = True
    manager._factor_sync_ok = True
    manager._factor_reader = type("R", (), {"signature": lambda self: 17})()
    manager._score_last_run = -999.0
    monkeypatch.setattr(sig_mod, "QSG_SCORE_INTERVAL", 0.0)
    monkeypatch.setattr(
        sig_mod,
        "factors_snapshot",
        lambda: ([{"name": "a", "symbol": "X.SZ"}], 1),
    )

    await manager._run_score()
    assert engine.calls == 1

    manager._score_last_run = -999.0
    monkeypatch.setattr(
        sig_mod,
        "factors_snapshot",
        lambda: ([{"name": "a", "symbol": "X.SZ"}], 2),
    )
    await manager._run_score()

    assert engine.calls == 2
    assert manager._score_factor_generation == 2


@pytest.mark.asyncio
async def test_poll_factors_tracks_sync_success_and_failure(monkeypatch):
    manager = SignalIngestManager()
    manager._factor_reader = type(
        "R", (), {"read_changed": lambda self: {}}
    )()

    await manager._poll_factors()
    assert manager._factor_sync_ok is True

    def fail(self):
        raise RuntimeError("segment read failed")

    manager._factor_reader = type("R", (), {"read_changed": fail})()
    await manager._poll_factors()
    assert manager._factor_sync_ok is False


@pytest.mark.asyncio
async def test_run_score_reports_repository_error(monkeypatch):
    class BrokenRepository:
        def board_pool(self, trade_date):
            raise FileNotFoundError("wrong db")

    class FakeEngine:
        repository = BrokenRepository()

        def preload(self):
            return None

    manager = SignalIngestManager()
    manager._date = "20260909"
    manager._score_engine = FakeEngine()
    manager._score_model_ready = True
    manager._factor_sync_ok = True
    manager._factor_reader = type("R", (), {"signature": lambda self: 17})()
    manager._score_last_run = -999.0
    monkeypatch.setattr(sig_mod, "QSG_SCORE_INTERVAL", 0.0)

    await manager._run_score()

    assert "wrong db" in manager.score_degraded
    assert manager._score_failed_count == 1


@pytest.mark.asyncio
async def test_poll_updates_board_before_score(monkeypatch):
    manager = SignalIngestManager()
    order = []

    async def wait_open(reader, segment, tag):
        return None

    async def quote():
        order.append("quote")

    async def factors():
        order.append("factors")

    async def board():
        order.append("board")

    async def score():
        order.append("score")
        manager._active = False

    async def drain():
        return None

    monkeypatch.setattr(manager, "_wait_open", wait_open)
    monkeypatch.setattr(manager, "_poll_quote_ingest", quote)
    monkeypatch.setattr(manager, "_poll_factors", factors)
    monkeypatch.setattr(manager, "_update_board_snapshots", board)
    monkeypatch.setattr(manager, "_run_score", score)
    monkeypatch.setattr(manager, "_drain_quote_ingest_once", drain)
    monkeypatch.setattr(manager, "_drain_factors_once", drain)
    manager._active = True
    manager._reader = _FakeReader()
    manager._factor_reader = _FakeReader()

    await manager._poll_loop()

    assert order == ["quote", "factors", "board", "score"]

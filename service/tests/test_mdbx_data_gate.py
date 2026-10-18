"""当日行情门闩（gate）+ 交易日历 + 退出归因单元测试。

覆盖场景：后端 09:00 启动、当日 MDBX 库 09:15 才由 quote_server 创建。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.quote import gate as gate_mod
from app.quote import mdbx_source as mdbx_mod
from app.quote import signal_ingest as sig_mod
from app.quote import trade_calendar as tcal_mod
from app.quote.control import QuoteControl
from app.quote.gate import (
    CLEAN,
    CRASHED,
    GAVE_UP,
    NOT_READY,
    OPEN,
    SUPERSEDED,
    MdbxDataGate,
    RetryBudget,
    StderrTail,
    classify_exit,
    db_dir,
    mdbx_ready,
)
from app.quote.mdbx_source import MdbxQuoteSource
from app.quote.signal_ingest import SignalIngestManager

DATE = "20261013"
NON_TRADING = "20261010"


# ── 工具 ────────────────────────────────────────────────────────────────
def _day_dir(root, date, ready=False):
    day = root / date
    day.mkdir(parents=True, exist_ok=True)
    if ready:
        (day / "mdbx.dat").touch()
    return day


class _FakeCursorStore:
    """替换 MdbxCursorStore，避免测试写真实 SQLite。"""

    def __init__(self, start: int = 1) -> None:
        self.start = start
        self.saved: list[int] = []

    def load(self, date: str) -> int:
        return self.start

    def save(self, date: str, cursor: int) -> None:
        self.saved.append(cursor)


class _FakeProc:
    def __init__(self, returncode=None):
        self.returncode = returncode


def _tick_line(recv_idx: int) -> str:
    return json.dumps(
        {
            "code": "600088",
            "time": "09:31:00.000",
            "price": 13.4,
            "pre_close": 12.18,
            "open": 12.2,
            "high": 13.4,
            "low": 12.1,
            "upper_limit": 13.4,
            "lower_limit": 10.96,
            "recv_idx": recv_idx,
        }
    )


# ── 就绪判定 / 退出归因 ─────────────────────────────────────────────────
def test_mdbx_ready_requires_dat_file(tmp_path):
    assert db_dir(DATE, str(tmp_path)) == str(tmp_path / DATE)
    _day_dir(tmp_path, DATE)
    # 只有目录不算就绪：目录可能先建、MDBX env 还没初始化
    assert not mdbx_ready(DATE, str(tmp_path))
    _day_dir(tmp_path, DATE, ready=True)
    assert mdbx_ready(DATE, str(tmp_path))


@pytest.mark.parametrize(
    "rc,stderr,expect",
    [
        (0, "", CLEAN),
        (0, "anything", CLEAN),
        (1, "open db fail: dir not found: /srv/quote/data/20261013", NOT_READY),
        (1, "qsg-signal-live 失败: MDBX 日期目录不存在: /srv/quote/data/x（降级）", NOT_READY),
        (1, "[quote_db] env needs recovery (crash left unfinished txn)", NOT_READY),
        (1, "error: mdbx_env_open ... WANNA_RECOVERY", NOT_READY),
        (1, "quote-ingest error: 磁盘 I/O 错误", CRASHED),
        (134, "Aborted (core dumped)", CRASHED),
    ],
)
def test_classify_exit(rc, stderr, expect):
    assert classify_exit(rc, stderr) == expect


def test_retry_budget_backoff_then_window_cap():
    budget = RetryBudget()
    now = 1_000.0
    assert budget.due(now)
    assert budget.record(now) == 10.0
    assert budget.record(now) == 30.0
    assert budget.record(now) == 120.0
    assert budget.record(now) == 120.0  # 退避序列封顶
    assert budget.exhausted_reason(now) is None
    budget.record(now)
    assert "重启超限" in budget.exhausted_reason(now)


def test_retry_budget_fast_fail_limiter():
    budget = RetryBudget(
        backoff=(1.0,), window=3600.0, max_restarts=100, fast_window=60.0, fast_max=10
    )
    for i in range(10):
        budget.record(1_000.0 + i)
    assert "快速失败限流" in budget.exhausted_reason(1_009.0)


def test_stderr_tail_keeps_last_lines():
    tail = StderrTail(maxlen=3)
    for i in range(5):
        tail.add(f"line{i}")
    assert tail.text() == "line2\nline3\nline4"


# ── 门闩 ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_gate_opens_when_file_appears(tmp_path, monkeypatch):
    """9:00 布防，9:15 文件出现 → 门闩打开（决定 2）。"""
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)

    gate = MdbxDataGate()
    gen = gate.arm(DATE)
    assert gate.outcome is None  # 还没打开
    assert not await asyncio.wait_for(_wait_briefly(gate, gen), 0.1)

    _day_dir(tmp_path, DATE, ready=True)
    assert await asyncio.wait_for(gate.wait(gen), 5) == OPEN


async def _wait_briefly(gate: MdbxDataGate, gen: int) -> bool:
    """短暂等待：门闩若立刻打开返回 True，否则 False。"""
    try:
        await asyncio.wait_for(gate.wait(gen), 0.05)
        return True
    except asyncio.TimeoutError:
        return False


@pytest.mark.asyncio
async def test_gate_arm_is_idempotent_and_shared(tmp_path, monkeypatch):
    """QuoteControl 与 SignalIngestManager 各自 arm 不能互相顶掉（决定 3）。"""
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)

    gate = MdbxDataGate()
    gen1 = gate.arm(DATE)
    gen2 = gate.arm(DATE)
    assert gen1 == gen2

    _day_dir(tmp_path, DATE, ready=True)
    assert await asyncio.wait_for(gate.wait(gen1), 5) == OPEN
    # 第二个等待者拿到同一结果
    assert await asyncio.wait_for(gate.wait(gen2), 5) == OPEN


@pytest.mark.asyncio
async def test_gate_rearms_when_date_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)

    gate = MdbxDataGate()
    old = gate.arm(DATE)
    new = gate.arm("20261014")
    assert new != old
    assert await gate.wait(old) == SUPERSEDED


@pytest.mark.asyncio
async def test_gate_gives_up_past_wait_deadline(tmp_path, monkeypatch):
    """Q3：超过 QUOTE_DATA_WAIT_UNTIL 仍无数据 → gave_up（不是 degraded）。"""
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)
    monkeypatch.setattr(gate_mod, "GATE_WAIT_UNTIL", "00:00")

    gate = MdbxDataGate()
    gen = gate.arm(DATE)
    assert await asyncio.wait_for(gate.wait(gen), 5) == GAVE_UP
    assert gate_mod.gate_status(DATE) == GAVE_UP


@pytest.mark.asyncio
async def test_gate_cancel_supersedes_waiters(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)

    gate = MdbxDataGate()
    gen = gate.arm(DATE)
    gate.cancel()
    assert await asyncio.wait_for(gate.wait(gen), 5) == SUPERSEDED


@pytest.mark.asyncio
async def test_gate_status_open_when_ready_even_after_deadline(tmp_path, monkeypatch):
    """盘后重启（文件已在）：门闩立即可开，不因过了 16:00 而放弃。"""
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_WAIT_UNTIL", "00:00")
    _day_dir(tmp_path, DATE, ready=True)

    assert gate_mod.gate_status(DATE) == OPEN
    gate = MdbxDataGate()
    assert await asyncio.wait_for(gate.wait(gate.arm(DATE)), 5) == OPEN


# ── 交易日历 ────────────────────────────────────────────────────────────
def test_resolve_trade_date_non_trading(monkeypatch):
    monkeypatch.setattr(tcal_mod, "TRADE_DATE_OVERRIDE", NON_TRADING)
    monkeypatch.setattr(tcal_mod, "is_trading_day", lambda date, **kw: False)
    tcal_mod.reset_cache()
    assert tcal_mod.resolve_trade_date(strict=True) is None


def test_resolve_trade_date_trading(monkeypatch):
    monkeypatch.setattr(tcal_mod, "TRADE_DATE_OVERRIDE", DATE)
    monkeypatch.setattr(tcal_mod, "is_trading_day", lambda date, **kw: True)
    tcal_mod.reset_cache()
    assert tcal_mod.resolve_trade_date(strict=True) == DATE


def test_resolve_trade_date_tolerant_on_calendar_failure(monkeypatch):
    """strict=False（SignalIngestManager）：日历挂了也不杀进程，保守按交易日等门闩。"""
    monkeypatch.setattr(tcal_mod, "TRADE_DATE_OVERRIDE", DATE)

    def _boom(date, **kw):
        raise tcal_mod.TradingCalendarError("trade_cal 超时")

    monkeypatch.setattr(tcal_mod, "is_trading_day", _boom)
    tcal_mod.reset_cache()
    assert tcal_mod.resolve_trade_date(strict=False) == DATE


def test_fetch_is_trading_day_wraps_errors(monkeypatch):
    import app.sector.tushare_client as tc

    class _Client:
        def __init__(self, token):
            raise RuntimeError("token 缺失")

    monkeypatch.setattr(tc, "TushareClient", _Client)
    monkeypatch.setattr(tc, "load_token", lambda: "")
    with pytest.raises(tcal_mod.TradingCalendarError):
        tcal_mod.fetch_is_trading_day(DATE)


# ── QuoteControl live ───────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_quote_control_live_non_trading_day_is_idle(monkeypatch):
    monkeypatch.setattr(
        tcal_mod, "live_trade_date_or_die", lambda: None
    )
    control = QuoteControl(consume=lambda tick: None)
    state = await control.switch("live")
    assert state.mode == "live"
    assert state.running is False
    await control.shutdown()


@pytest.mark.asyncio
async def test_quote_control_start_initial_non_trading_day(monkeypatch):
    monkeypatch.setattr(tcal_mod, "live_trade_date_or_die", lambda: None)
    monkeypatch.delenv("QUOTE_REPLAY_CSV", raising=False)
    control = QuoteControl(consume=lambda tick: None)
    await control.start_initial()
    assert control.state.mode == "live"
    assert control.state.running is False
    await control.shutdown()


# ── MdbxQuoteSource：门闩 + 退出归因 ────────────────────────────────────
@pytest.mark.asyncio
async def test_mdbx_source_skips_non_trading_day(monkeypatch):
    monkeypatch.setattr(tcal_mod, "cached_verdict", lambda date: False)
    source = MdbxQuoteSource(date=NON_TRADING, cursor_store=_FakeCursorStore())
    assert [tick async for tick in source.stream()] == []


@pytest.mark.asyncio
async def test_mdbx_source_waits_for_gate_then_consumes(tmp_path, monkeypatch):
    """先无数据 → 不 spawn；数据出现 → 自动读取（9:00 启动、9:15 建库）。"""
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)
    monkeypatch.setattr(mdbx_mod, "mdbx_gate", MdbxDataGate())
    monkeypatch.setattr(tcal_mod, "cached_verdict", lambda date: True)

    # 假 reader：输出 2 条 tick 后正常退出
    fake_bin = tmp_path / "fake_quote_live"
    fake_bin.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"sys.stdout.write({_tick_line(9)!r} + '\\n')\n"
        f"sys.stdout.write({_tick_line(10)!r} + '\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)
    monkeypatch.setattr(mdbx_mod, "QUOTE_LIVE_BIN", str(fake_bin))

    store = _FakeCursorStore()
    source = MdbxQuoteSource(date=DATE, cursor_store=store)

    async def _publish_later():
        await asyncio.sleep(0.1)
        _day_dir(tmp_path, DATE, ready=True)

    asyncio.create_task(_publish_later())
    ticks = await asyncio.wait_for(_collect(source), 5)
    assert [t.recv_idx for t in ticks] == [9, 10]
    assert 10 in store.saved or store.saved[-1] == 11


async def _collect(source) -> list:
    return [tick async for tick in source.stream()]


@pytest.mark.asyncio
async def test_mdbx_source_gives_up_when_deadline_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)
    monkeypatch.setattr(gate_mod, "GATE_WAIT_UNTIL", "00:00")
    monkeypatch.setattr(mdbx_mod, "mdbx_gate", MdbxDataGate())
    monkeypatch.setattr(tcal_mod, "cached_verdict", lambda date: True)

    source = MdbxQuoteSource(date=DATE, cursor_store=_FakeCursorStore())
    assert await asyncio.wait_for(_collect(source), 5) == []


# ── SignalIngestManager：门闩 + 链路一监督 ───────────────────────────────
@pytest.mark.asyncio
async def test_signal_ingest_after_gate_superseded_does_not_launch(monkeypatch):
    manager = SignalIngestManager()
    gate = MdbxDataGate()
    monkeypatch.setattr(sig_mod, "mdbx_gate", gate)
    launched = []

    async def _fake_launch(mode, date, speed):
        launched.append(mode)

    monkeypatch.setattr(manager, "_launch", _fake_launch)
    gen = gate.arm(DATE)
    gate.cancel()
    await manager._after_gate(gen, "live", DATE, 0.0)
    assert launched == []


@pytest.mark.asyncio
async def test_signal_ingest_after_gate_open_launches(monkeypatch, tmp_path):
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_POLL_MS", 20)
    manager = SignalIngestManager()
    gate = MdbxDataGate()
    monkeypatch.setattr(sig_mod, "mdbx_gate", gate)
    launched = []

    async def _fake_launch(mode, date, speed):
        launched.append(mode)

    monkeypatch.setattr(manager, "_launch", _fake_launch)
    _day_dir(tmp_path, DATE, ready=True)
    await manager._after_gate(gate.arm(DATE), "live", DATE, 0.0)
    assert launched == ["live"]


def test_signal_ingest_marks_unavailable_links(monkeypatch):
    manager = SignalIngestManager()
    monkeypatch.setattr(manager, "_binary_ready", staticmethod(lambda: False))
    monkeypatch.setattr(manager, "_factor_binary_ready", staticmethod(lambda: False))
    manager._mark_unavailable_links()
    assert "quote-ingest 不可用" in manager.degraded
    assert "qsg-signal-live 不可用" in manager.factor_degraded


@pytest.mark.asyncio
async def test_link1_clean_exit_not_restarted(monkeypatch):
    manager = SignalIngestManager()
    manager._proc = _FakeProc(returncode=0)
    spawned = []

    async def _fake_spawn(mode, date, speed):
        spawned.append(mode)

    monkeypatch.setattr(manager, "_spawn_quote_ingest", _fake_spawn)
    await manager._maybe_restart_quote_ingest()
    assert spawned == []
    assert manager._proc_closed
    assert not manager.degraded


@pytest.mark.asyncio
async def test_link1_not_ready_waits_without_budget(tmp_path, monkeypatch):
    """决定 5：当日行情未就绪 → 回门闩等待，不消耗崩溃预算、不降级。"""
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    manager = SignalIngestManager()
    manager._date = DATE
    manager._proc = _FakeProc(returncode=1)
    manager._proc_tail.add("open db fail: dir not found: /srv/quote/data/20261013")
    spawned = []

    async def _fake_spawn(mode, date, speed):
        spawned.append(mode)

    monkeypatch.setattr(manager, "_spawn_quote_ingest", _fake_spawn)
    await manager._maybe_restart_quote_ingest()

    assert spawned == []
    assert manager._proc_budget.failures == 0
    assert not manager.degraded


@pytest.mark.asyncio
async def test_link1_not_ready_after_deadline_degrades(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    monkeypatch.setattr(gate_mod, "GATE_WAIT_UNTIL", "00:00")
    manager = SignalIngestManager()
    manager._date = DATE
    manager._proc = _FakeProc(returncode=1)
    manager._proc_tail.add("dir not found: /srv/quote/data/20261013")

    await manager._maybe_restart_quote_ingest()
    assert "未就绪" in manager.degraded


@pytest.mark.asyncio
async def test_link1_crash_restarts_with_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_mod, "MDBX_ROOT", str(tmp_path))
    manager = SignalIngestManager()
    manager._date = DATE
    manager._proc = _FakeProc(returncode=1)
    manager._proc_tail.add("quote-ingest error: 磁盘 I/O 错误")
    spawned = []

    async def _fake_spawn(mode, date, speed):
        spawned.append(mode)

    async def _fake_wait_open(*args, **kwargs):
        return None

    monkeypatch.setattr(manager, "_spawn_quote_ingest", _fake_spawn)
    monkeypatch.setattr(manager, "_wait_open", _fake_wait_open)
    monkeypatch.setattr(
        sig_mod.SignalIngestManager, "_reset_segment", staticmethod(lambda segment: None)
    )

    await manager._maybe_restart_quote_ingest()
    assert spawned == ["live"]
    assert manager._proc_budget.failures == 1
    # 退避序列首个间隔为 10s（与因子宿主口径一致）
    assert manager._proc_budget.next_retry > 0.0

    manager._proc = _FakeProc(returncode=1)
    await manager._maybe_restart_quote_ingest()
    assert spawned == ["live"]  # 退避期内不重启

"""tick 出口（quote_live 协议并入因子宿主）单元测试。

见 ``docs/plan_merge_quote_live_into_host.md``：宿主 stdout 的 tick JSONL 由
``SignalIngestManager`` 抽到有界队列，供 QuoteControl 单订阅者消费。
"""

from __future__ import annotations

import asyncio

import pytest

from app.quote import signal_ingest as sig_mod
from app.quote.signal_ingest import SignalIngestManager


def _lines(manager: SignalIngestManager) -> list[bytes]:
    return list(manager._tick_queue._queue)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_subscribe_ticks_yields_lines_then_ends_on_reset():
    manager = SignalIngestManager()
    manager._reset_tick_feed()
    got: list[bytes] = []

    async def consume():
        async for line in manager.subscribe_ticks():
            got.append(line)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0)
    manager._tick_queue.put_nowait(b"a\n")
    manager._tick_queue.put_nowait(b"b\n")
    manager._reset_tick_feed()  # 换模式/停止：旧订阅者收到 None 结束
    await asyncio.wait_for(task, 2)
    assert got == [b"a\n", b"b\n"]


@pytest.mark.asyncio
async def test_tick_drain_puts_lines_and_backpressures_on_full(monkeypatch):
    """队列满时不丢弃：drain 等待消费（反压到宿主读线程）。"""
    monkeypatch.setattr(sig_mod, "QSG_TICK_QUEUE_MAX", 1)
    manager = SignalIngestManager()
    manager._reset_tick_feed()
    manager._active = True

    class _Proc:
        class stdout:  # noqa: N801
            @staticmethod
            async def readline():
                return b"x\n"

    manager._start_tick_drain(_Proc(), "fake")
    await asyncio.sleep(0.05)
    assert _lines(manager) == [b"x\n"]  # 第二条被背压挡住，未丢弃
    assert manager._tick_drain is not None and not manager._tick_drain.done()


@pytest.mark.asyncio
async def test_tick_drain_ends_on_eof(monkeypatch):
    manager = SignalIngestManager()
    manager._reset_tick_feed()

    class _Proc:
        class stdout:  # noqa: N801
            @staticmethod
            async def readline():
                return b""

    manager._start_tick_drain(_Proc(), "fake")
    await asyncio.sleep(0.05)
    assert manager._tick_drain is not None and manager._tick_drain.done()


def test_tick_out_args_only_on_owner_chain(monkeypatch):
    manager = SignalIngestManager()
    manager._date = "20261201"
    manager._tick_out_enabled = True
    manager._tick_owner = "live"
    monkeypatch.setattr(sig_mod, "QSG_TICK_RESUME", False)
    assert manager._tick_out_args("live") == ["--tick-out"]
    assert manager._tick_out_args("primary") == []

    manager._tick_out_enabled = False
    assert manager._tick_out_args("live") == []


def test_tick_owner_resolution(monkeypatch):
    manager = SignalIngestManager()
    monkeypatch.setattr(sig_mod, "QSG_TICK_CHAIN", "primary")
    assert manager._resolve_tick_owner() == "primary"
    monkeypatch.setattr(sig_mod, "QSG_TICK_CHAIN", "live")
    assert manager._resolve_tick_owner() == "live"
    # auto：没有第二链 → 主链
    monkeypatch.setattr(sig_mod, "QSG_TICK_CHAIN", "auto")
    manager._factor_live = False
    assert manager._resolve_tick_owner() == "primary"
    manager._factor_live = True
    monkeypatch.setattr(manager, "_factor_live_ready", lambda: True)
    assert manager._resolve_tick_owner() == "live"

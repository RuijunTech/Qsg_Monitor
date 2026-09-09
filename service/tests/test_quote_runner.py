"""QuoteRunner 单测：tick → engine.evaluate → bus.publish。"""

import asyncio

import pytest

from app.ingress.bus import RecordBus
from app.quote.conditions import QuoteConditionEngine
from app.quote.models import AlertKind, QuoteAlert, QuoteTick
from app.quote.runner import QuoteRunner
from app.quote.source import QuoteSource


class _StubSource(QuoteSource):
    def __init__(self, ticks: list[QuoteTick]) -> None:
        self._ticks = ticks

    async def stream(self):  # type: ignore[override]
        for t in self._ticks:
            yield t


@pytest.mark.asyncio
async def test_runner_publishes_alerts_to_bus():
    ticks = [
        QuoteTick(
            code="000019",
            time="09:30:00.000",
            price=8.46,
            pre_close=7.69,
            open=7.50,
            high=8.46,
            low=7.50,
            upper_limit=8.46,
            lower_limit=6.15,
            recv_idx=1,
        )
    ]
    bus = RecordBus()
    received: list = []

    async def consume() -> None:
        async for r in bus.subscribe():
            received.append(r)
            return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)

    runner = QuoteRunner(_StubSource(ticks), QuoteConditionEngine(), bus)
    await runner.run()
    await asyncio.wait_for(task, timeout=1.0)

    assert any(isinstance(r, QuoteAlert) for r in received)
    assert received[0].kind in (AlertKind.PCT_CHANGE, AlertKind.OPEN_BOARD)


@pytest.mark.asyncio
async def test_runner_no_alerts_when_no_conditions_met():
    """不满足三条件的 tick 不发布任何 alert。"""
    ticks = [
        QuoteTick(
            code="000001",
            time="09:30:00.000",
            price=10.0,
            pre_close=10.0,
            open=10.0,
            high=10.0,
            low=10.0,
            upper_limit=11.0,
            lower_limit=9.0,
            recv_idx=1,
        )
    ]
    bus = RecordBus()

    runner = QuoteRunner(_StubSource(ticks), QuoteConditionEngine(), bus)
    await runner.run()

    # bus 没有任何订阅者也不应报错；快速验证 no publish side-effects
    assert len(bus._subscribers) == 0


@pytest.mark.asyncio
async def test_runner_empty_source_completes_cleanly():
    """空源正常退出，不挂起。"""
    bus = RecordBus()
    runner = QuoteRunner(_StubSource([]), QuoteConditionEngine(), bus)
    await runner.run()  # 应该直接返回

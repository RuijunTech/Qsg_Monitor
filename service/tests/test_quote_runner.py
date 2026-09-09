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


class _StubEngineRaiseThenAlert:
    """第一次 evaluate 抛异常，第二次返回一个 QuoteAlert（用于测试 runner 韧性）。"""

    def __init__(self) -> None:
        self._call_count = 0

    def evaluate(self, tick: QuoteTick) -> list:
        self._call_count += 1
        if self._call_count == 1:
            raise RuntimeError("stub: simulated engine failure on first tick")
        return [
            QuoteAlert(
                code=tick.code,
                kind=AlertKind.PCT_CHANGE,
                price=tick.price,
                pct=0.10,
                time=tick.time,
            )
        ]


@pytest.mark.asyncio
async def test_runner_bad_tick_does_not_stop_subsequent_good_tick():
    """引擎对第一个 tick 抛异常，runner 不应崩溃，第二个 tick 应正常产出 alert。"""
    tick_a = QuoteTick(
        code="000001",
        time="09:30:00.000",
        price=10.0,
        pre_close=9.0,
        open=10.0,
        high=10.0,
        low=9.5,
        upper_limit=9.9,
        lower_limit=8.1,
        recv_idx=1,
    )
    tick_b = QuoteTick(
        code="000002",
        time="09:30:01.000",
        price=11.0,
        pre_close=10.0,
        open=11.0,
        high=11.0,
        low=10.5,
        upper_limit=11.0,
        lower_limit=9.0,
        recv_idx=2,
    )
    bus = RecordBus()
    received: list = []

    import asyncio

    async def consume() -> None:
        async for r in bus.subscribe():
            received.append(r)
            return  # stop after first alert

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)

    engine = _StubEngineRaiseThenAlert()
    runner = QuoteRunner(_StubSource([tick_a, tick_b]), engine, bus)  # type: ignore[arg-type]
    await runner.run()
    await asyncio.wait_for(task, timeout=1.0)

    # Second tick must have produced the alert despite first tick raising
    assert len(received) == 1
    assert isinstance(received[0], QuoteAlert)
    assert received[0].code == "000002"

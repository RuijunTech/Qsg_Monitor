"""RecordBus pub/sub 测试。"""

import asyncio

import pytest

from app.ingress.bus import RecordBus
from app.ingress.records import SignalRecord


@pytest.mark.asyncio
async def test_subscriber_receives_published_record():
    bus = RecordBus()
    rec = SignalRecord(signal_id="pct_change", symbol="600000.SH", timestamp=1, score=0.1)
    received = []

    async def consume():
        async for r in bus.subscribe():
            received.append(r)
            return  # 收到一条即退出

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)  # 等订阅者注册并挂起
    bus.publish(rec)
    await asyncio.wait_for(task, timeout=1.0)

    assert len(received) == 1
    assert received[0].signal_id == "pct_change"


@pytest.mark.asyncio
async def test_multiple_subscribers_all_receive():
    bus = RecordBus()
    rec = SignalRecord(signal_id="pct_change", symbol="600000.SH", timestamp=1, score=0.1)
    got = {"a": [], "b": []}

    async def consume(name: str):
        async for r in bus.subscribe():
            got[name].append(r)
            return

    t1 = asyncio.create_task(consume("a"))
    t2 = asyncio.create_task(consume("b"))
    await asyncio.sleep(0.05)
    bus.publish(rec)
    await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0)

    assert len(got["a"]) == 1
    assert len(got["b"]) == 1

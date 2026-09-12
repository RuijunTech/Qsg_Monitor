"""ReplayControl 暂停/继续/极速快进 单元测试。"""

import asyncio

import pytest

from app.quote.csv_replay import CsvReplayQuoteSource, ReplayControl


def _write_csv(path, times):
    header = "code,time,price,pre_close,open,high,low,upper_limit,lower_limit,recv_idx\n"
    lines = [header]
    for i, t in enumerate(times):
        lines.append(f"000001,{t},10.0,9.9,9.9,10.1,9.8,10.9,8.9,{i}\n")
    path.write_text("".join(lines), encoding="utf-8")
    return str(path)


@pytest.mark.asyncio
async def test_seek_fast_forwards_then_pauses(tmp_path):
    # 极速快进到 09:31，应吐出 <=09:31 的 tick 后暂停，不再继续
    times = [f"09:30:{s:02d}.000" for s in range(0, 60, 10)] + \
            [f"09:31:{s:02d}.000" for s in range(0, 60, 10)] + \
            [f"09:32:{s:02d}.000" for s in range(0, 60, 10)]
    csv = _write_csv(tmp_path / "t.csv", times)
    ctl = ReplayControl()
    ctl.seek(9 * 3600_000 + 31 * 60_000)  # 09:31:00
    src = CsvReplayQuoteSource(csv, speed=1.0, control=ctl)

    seen = []

    async def consume():
        async for tick in src.stream():
            seen.append(tick.time)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.3)  # 极速快进很快到 09:31 并暂停
    # 到达 09:31:00 后暂停，最后一条应为 09:31:00.000
    assert ctl.paused is True
    assert seen[-1] == "09:31:00.000"
    assert "09:32:00.000" not in seen
    task.cancel()


@pytest.mark.asyncio
async def test_pause_blocks_then_resume(tmp_path):
    times = [f"09:30:{s:02d}.000" for s in range(0, 60, 5)]
    csv = _write_csv(tmp_path / "t.csv", times)
    ctl = ReplayControl()
    ctl.pause()  # 一开始就暂停
    src = CsvReplayQuoteSource(csv, speed=0.0, control=ctl)

    seen = []

    async def consume():
        async for tick in src.stream():
            seen.append(tick.time)

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    assert seen == []  # 暂停中，无输出
    ctl.resume()
    await asyncio.sleep(0.1)
    assert len(seen) > 0  # 继续后开始吐 tick
    task.cancel()


@pytest.mark.asyncio
async def test_resume_clears_seek(tmp_path):
    ctl = ReplayControl()
    ctl.seek(9 * 3600_000)
    assert ctl.is_seeking() is True
    ctl.resume()
    assert ctl.is_seeking() is False
    assert ctl.paused is False

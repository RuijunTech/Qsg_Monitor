"""csv_replay 节奏（speed / delay）单元测试。"""

import time

import pytest

from app.quote.csv_replay import CsvReplayQuoteSource, parse_tick_time_ms


def test_parse_tick_time_ms():
    assert parse_tick_time_ms("09:30:01.500") == 9 * 3600_000 + 30 * 60_000 + 1000 + 500
    assert parse_tick_time_ms("00:00:00.000") == 0
    assert parse_tick_time_ms("bad") is None
    assert parse_tick_time_ms("09:30") is None


def _write_csv(path, times):
    header = "code,time,price,pre_close,open,high,low,upper_limit,lower_limit,recv_idx\n"
    lines = [header]
    for i, t in enumerate(times):
        lines.append(f"000001,{t},10.0,9.9,9.9,10.1,9.8,10.9,8.9,{i}\n")
    path.write_text("".join(lines), encoding="utf-8")
    return str(path)


@pytest.mark.asyncio
async def test_speed_pacing_uses_tick_time(tmp_path):
    # 相邻 tick 相差 1 秒，speed=10 → 每步约 0.1s，共 2 步 ≈ 0.2s
    csv = _write_csv(tmp_path / "t.csv",
                     ["09:30:00.000", "09:30:01.000", "09:30:02.000"])
    src = CsvReplayQuoteSource(csv, speed=10.0)
    t0 = time.monotonic()
    ticks = [t async for t in src.stream()]
    elapsed = time.monotonic() - t0
    assert len(ticks) == 3
    assert 0.1 <= elapsed < 0.6  # 有按 tick.time 节奏 sleep，但被加速


@pytest.mark.asyncio
async def test_full_speed_no_sleep(tmp_path):
    csv = _write_csv(tmp_path / "t.csv",
                     ["09:30:00.000", "09:31:00.000", "09:32:00.000"])
    src = CsvReplayQuoteSource(csv)  # speed=0 delay=0 → 全速
    t0 = time.monotonic()
    ticks = [t async for t in src.stream()]
    elapsed = time.monotonic() - t0
    assert len(ticks) == 3
    assert elapsed < 0.2  # 不 sleep


@pytest.mark.asyncio
async def test_speed_caps_large_gap(tmp_path):
    # 跨午休 11:30→13:00 的大间隔应被 MAX_GAP_SECONDS 截断，不长时间空等
    csv = _write_csv(tmp_path / "t.csv", ["11:30:00.000", "13:00:00.000"])
    src = CsvReplayQuoteSource(csv, speed=1.0)
    t0 = time.monotonic()
    ticks = [t async for t in src.stream()]
    elapsed = time.monotonic() - t0
    assert len(ticks) == 2
    assert elapsed < 3.5  # 截断到 MAX_GAP_SECONDS=3

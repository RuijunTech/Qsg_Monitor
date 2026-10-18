"""实时分钟 Bar 缓存：分钟水位只前进、清理不重复触发、gc 节流。

背景（CPU 排查）：回放 tick 可能乱序，原实现把 ``current_minute`` 无条件
改成“最后一条 tick 的分钟”，导致 09:31 与 09:32 交错时反复触发全表清理
（占总 CPU ~8%，其中还有每次 ``gc.collect()`` 的全线程暂停）。
"""

import time

from app.market import realtime_bar
from app.market.realtime_bar import RealtimeBarCache
from app.quote.models import QuoteTick


def _tick(code: str, tm: str, price: float = 10.0) -> QuoteTick:
    return QuoteTick(
        code=code,
        time=tm,
        price=price,
        pre_close=10.0,
        open=10.0,
        high=price,
        low=price,
        upper_limit=11.0,
        lower_limit=9.0,
        recv_idx=0,
    )


def _spy_clear(cache, monkeypatch):
    calls: list[str] = []
    original = cache._clear_old_windows

    def spy(minute):
        calls.append(minute)
        original(minute)

    monkeypatch.setattr(cache, "_clear_old_windows", spy)
    return calls


def test_out_of_order_minute_does_not_retrigger_clear(monkeypatch):
    cache = RealtimeBarCache()
    cache.update(_tick("000001.SZ", "09:31:00"))  # 首条 tick 建立水位（会清一次）
    calls = _spy_clear(cache, monkeypatch)

    for tm in ("09:32:00", "09:31:30", "09:32:10", "09:31:59"):
        cache.update(_tick("000001.SZ", tm))

    assert calls == ["09:32:00"]  # 分钟只前进，不因乱序 tick 反复清理
    assert cache.current_minute == "09:32:00"


def test_minute_advances_clear_old_windows(monkeypatch):
    cache = RealtimeBarCache()
    cache.update(_tick("000001.SZ", "09:31:10"))
    cache.update(_tick("000002.SZ", "09:31:20"))
    calls = _spy_clear(cache, monkeypatch)

    cache.update(_tick("000001.SZ", "09:32:05"))

    assert calls == ["09:32:00"]
    assert list(cache.windows) == ["000001.SZ_09:32:00"]  # 09:31 的窗口已清掉


def test_same_minute_ticks_share_window():
    cache = RealtimeBarCache()
    cache.update(_tick("000001.SZ", "09:31:00", 10.0))
    cache.update(_tick("000001.SZ", "09:31:40", 10.5))

    window = cache.windows["000001.SZ_09:31:00"]
    assert len(window.ticks) == 2


def test_gc_is_throttled_when_many_windows_cleared(monkeypatch):
    cache = RealtimeBarCache()
    cache.update(_tick("000000.SZ", "09:31:00"))  # 建立 current_minute

    # 造 200 个 09:31 窗口，触发一次清理（>100 → 原实现每次都 gc.collect）
    for i in range(200):
        cache.windows[f"{i:06d}.SZ_09:31:00"] = realtime_bar.MinuteWindow(f"{i:06d}.SZ", "09:31:00")

    gc_calls: list[int] = []
    monkeypatch.setattr(realtime_bar.gc, "collect", lambda: gc_calls.append(1))

    cache._last_gc = time.monotonic()  # 刚刚 gc 过 → 本次节流
    cache.update(_tick("000001.SZ", "09:32:00"))
    assert gc_calls == []

    cache._last_gc = 0.0  # 距上次 gc 很久 → 允许兜底回收
    cache.windows["x"] = realtime_bar.MinuteWindow("x", "09:31:00")
    cache.windows.update(
        {f"y{i}": realtime_bar.MinuteWindow(f"y{i}", "09:31:00") for i in range(150)}
    )
    cache.update(_tick("000002.SZ", "09:33:00"))
    assert gc_calls == [1]

"""TickSnapshotCache.latest_tick_time 测试（回放当前时间）。"""

from app.market.snapshot import TickSnapshotCache
from app.quote.models import QuoteTick


def _tick(code: str, time: str) -> QuoteTick:
    return QuoteTick(
        code=code, time=time, price=10.0, pre_close=9.9, open=9.9,
        high=10.1, low=9.8, upper_limit=10.9, lower_limit=8.9, recv_idx=0,
    )


def test_latest_tick_time_empty_initially():
    cache = TickSnapshotCache()
    assert cache.latest_tick_time == ""


def test_latest_tick_time_tracks_max():
    cache = TickSnapshotCache()
    cache.update(_tick("000001", "09:30:00.000"))
    cache.update(_tick("000002", "09:31:15.500"))
    assert cache.latest_tick_time == "09:31:15.500"


def test_latest_tick_time_ignores_out_of_order():
    """乱序 tick 回跳不应让当前时间倒退。"""
    cache = TickSnapshotCache()
    cache.update(_tick("000001", "09:35:00.000"))
    cache.update(_tick("000002", "09:30:00.000"))  # 更早的 tick
    assert cache.latest_tick_time == "09:35:00.000"


def test_latest_tick_time_reset():
    cache = TickSnapshotCache()
    cache.update(_tick("000001", "09:30:00.000"))
    cache.reset()
    assert cache.latest_tick_time == ""

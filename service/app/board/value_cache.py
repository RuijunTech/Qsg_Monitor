"""看板实时列缓存：最新价 / 涨幅 / 成交额（``price / pct_chg / amount``）。

**为什么有这层**：这三列过去是「SQLite 当实时通道」——``*_snapshot`` 表每 0.5s
UPSERT，``build_rows`` 直接 SELECT。落库改成 5s 一拍后（``BOARD_SNAPSHOT_WRITE_S``），
展示值不能跟着变旧，于是读路径改成「内存优先、DB 兜底」：

1. **读**（``_snapshot_common.build_rows``）：``pick()`` 命中缓存就用缓存值，
   miss（缓存空 / 该 ts_code 无 tick / 日期不匹配）就用表里的落库值；
2. **惰性回填**：miss 时从 ``market_state.tick_cache``（每 tick 更新，见 ``app/main.py``
   的行情消费任务）取一次并缓存，不额外扫 shm；
3. **落库成功即清空**：``signal_ingest._update_board_snapshots`` 写完 6 张表后
   ``clear()`` 整表清空 → 下一次读 miss → 用刚写入的库值，随后再回填成实时值；
4. **按交易日隔离**：缓存只服务**当前摄入日**（``set_active_date``，日期变化即清空）。
   历史日期、服务刚启动（还没有 tick）一律 miss → 走 DB，避免把今天的实时价
   贴到历史看板上。

进程内单例：写（``signal_ingest``）与读（``board.broadcast`` / HTTP）在同一个
uvicorn 进程里。多 worker 时缓存不共享，语义只会退化成「读落库值」，不会读错数据。
"""
from __future__ import annotations

import threading

# 当前摄入交易日（signal_ingest 每轮同步）；空 = 没有实时链路，全部 miss。
_active_date: str = ""

_values: dict[str, tuple[float | None, float | None, float | None]] = {}
_lock = threading.Lock()

# 统计：便于 /health 或日志确认缓存是否真的命中（只增不减，进程生命周期内累计）。
_hits = 0
_misses = 0


def set_active_date(trade_date: str) -> None:
    """登记当前摄入日；日期变化时整表清空（不允许跨日复用实时值）。"""
    global _active_date
    trade_date = (trade_date or "").strip()
    with _lock:
        if trade_date == _active_date:
            return
        _active_date = trade_date
        _values.clear()


def get(
    ts_code: str, trade_date: str
) -> tuple[float | None, float | None, float | None] | None:
    """取 ``(price, pct_chg, amount)``；未命中返回 ``None``（调用方回落落库值）。

    命中后即使 ``tick_cache`` 继续变化也返回缓存值——缓存的生命周期由
    ``clear()``（落库后）与 ``set_active_date()``（换日）控制。
    """
    global _hits, _misses
    with _lock:
        if not _active_date or trade_date != _active_date:
            _misses += 1
            return None
        hit = _values.get(ts_code)
        if hit is not None:
            _hits += 1
            return hit

    # 惰性回填（锁外读 tick_cache，避免与行情消费任务争锁）
    from ..market import state as market_state

    snap = market_state.tick_cache.get(ts_code)
    if snap is None:
        with _lock:
            _misses += 1
        return None
    value = (
        _num(getattr(snap, "price", None)),
        _num(getattr(snap, "pct_chg", None)),
        _num(getattr(snap, "amount", None)),
    )
    with _lock:
        if trade_date == _active_date:  # 回填期间可能已换日/清空，避免写脏
            _values[ts_code] = value
        _hits += 1
    return value


def pick(
    ts_code: str,
    trade_date: str,
    stored_price: float | None,
    stored_pct_chg: float | None,
    stored_amount: float | None,
) -> tuple[float | None, float | None, float | None]:
    """合并「落库值」与「实时缓存值」，返回最终展示用的三列。

    规则（缺字段只回落该字段，不影响其它列）：
    - ``price``：缓存值 > 0 才用（0 不是合法成交价：竞价前/无 tick）；
    - ``pct_chg``：仅在缓存价可用时采用（没有有效价算出的涨幅无意义）；
    - ``amount``：缓存值 >= 0 且非 ``None`` 时采用。
    """
    live = get(ts_code, trade_date)
    if live is None:
        return stored_price, stored_pct_chg, stored_amount
    live_price, live_pct, live_amount = live
    price = stored_price
    pct_chg = stored_pct_chg
    amount = stored_amount
    if live_price is not None and live_price > 0:
        price = live_price
        if live_pct is not None:
            pct_chg = live_pct
    if live_amount is not None and live_amount >= 0:
        amount = live_amount
    return price, pct_chg, amount


def clear() -> None:
    """整表清空（落库成功后调用；下一次读 miss → 回落数据库）。"""
    with _lock:
        _values.clear()


def stats() -> dict[str, object]:
    """缓存状态（调试/健康检查用）。"""
    with _lock:
        return {
            "active_date": _active_date,
            "entries": len(_values),
            "hits": _hits,
            "misses": _misses,
        }


def _num(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None

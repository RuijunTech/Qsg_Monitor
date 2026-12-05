"""看板实时列缓存：最新价 / 涨幅 / 成交额（``price / pct_chg / amount``）。

**为什么有这层**：这三列过去是「SQLite 当实时通道」——``*_snapshot`` 表每 0.5s
UPSERT，``build_rows`` 直接 SELECT。落库改成 5s 一拍后（``BOARD_SNAPSHOT_WRITE_S``），
展示值不能跟着变旧，于是读路径改成「内存优先、DB 兜底」：

1. **帧内快照**：``broadcast.build_panels`` 每构建一帧先 ``begin_frame()``；同一帧内
   同一只票只从 ``market_state.tick_cache`` 取一次 → 6 张表看到同一个 tick，帧内
   价格/涨幅/金额互相一致；
2. **帧间必然刷新**：下一帧 ``begin_frame()`` 换一份空快照 → 一定重取 ``tick_cache``。
   展示值因此跟着 0.5s 的推帧节奏走，**不受 5s 落库周期限制**；
3. **没有帧上下文时直读**：不缓存、也不报错（单测/脚本单独调 ``build_rows``，
   ``freeze_auction_tables`` 这类非帧任务）；
4. **落库与缓存解耦**：``signal_ingest`` 写完 6 张表后仍调 ``clear()``，但那只是
   防御性清空，不再承担「让值变新」的职责（旧实现靠它失效，等于把刷新粒度绑回 5s）；
5. **按交易日隔离**：缓存只服务**当前摄入日**（``set_active_date``）。历史日期、
   服务刚启动（还没有 tick）一律 miss → 走 DB，避免把今天的实时价贴到历史看板上。

进程内单例：写（``signal_ingest``）与读（``board.broadcast`` / HTTP）在同一个
uvicorn 进程里。多 worker 时缓存不共享，语义只会退化成「读落库值」，不会读错数据。
"""
from __future__ import annotations

import threading

# 当前摄入交易日（signal_ingest 每轮同步）；空 = 没有实时链路，全部 miss。
_active_date: str = ""
_lock = threading.Lock()

# 每线程一帧快照（``{ts_code: (price, pct_chg, amount)}``，None = 不在帧内）。
# 用 thread-local 而不是全局表：构建跑在 ``asyncio.to_thread`` 的线程里，HTTP 请求
# 可能并发构建另一帧，各自一份快照才不会互相顶掉。
_local = threading.local()

# 统计：便于 /health 或日志确认缓存是否真的命中（进程生命周期内累计）。
_hits = 0
_misses = 0
_frames = 0


def begin_frame() -> int:
    """开始一帧：丢弃本线程上一帧的快照，返回帧号（仅调试/测试用）。"""
    global _frames
    with _lock:
        _frames += 1
        frame_no = _frames
    _local.frame = {}
    return frame_no


def set_active_date(trade_date: str) -> None:
    """登记当前摄入日；日期变化时丢弃本线程快照（跨日不复用实时值）。"""
    global _active_date
    trade_date = (trade_date or "").strip()
    with _lock:
        if trade_date == _active_date:
            return
        _active_date = trade_date
    # 其它线程靠 ``trade_date != _active_date`` 判定 miss，无需逐个清理。
    _local.frame = None


def get(
    ts_code: str, trade_date: str
) -> tuple[float | None, float | None, float | None] | None:
    """取 ``(price, pct_chg, amount)``；未命中返回 ``None``（调用方回落落库值）。

    命中范围仅限**当前帧**：``begin_frame()`` 之后同一帧内重复读同一只票复用第一次
    取到的 tick，帧一换就重新取 —— 帧内一致、帧间新鲜。
    """
    global _hits, _misses
    if not _active_date or trade_date != _active_date:
        _misses += 1
        return None

    frame = getattr(_local, "frame", None)
    if frame is not None:
        hit = frame.get(ts_code)
        if hit is not None:
            _hits += 1
            return hit

    # 无帧上下文 = 直读；有帧上下文 = 只在本帧缓存一次。
    from ..market import state as market_state

    snap = market_state.tick_cache.get(ts_code)
    if snap is None:
        _misses += 1
        return None
    value = (
        _num(getattr(snap, "price", None)),
        _num(getattr(snap, "pct_chg", None)),
        _num(getattr(snap, "amount", None)),
    )
    if frame is not None:
        frame[ts_code] = value
    _hits += 1
    return value


def pick(
    ts_code: str,
    trade_date: str,
    stored_price: float | None,
    stored_pct_chg: float | None,
    stored_amount: float | None,
) -> tuple[float | None, float | None, float | None]:
    """合并「落库值」与「实时值」，返回最终展示用的三列。

    规则（缺字段只回落该字段，不影响其它列）：
    - ``price``：实时值 > 0 才用（0 不是合法成交价：竞价前/无 tick）；
    - ``pct_chg``：仅在实时价可用时采用（没有有效价算出的涨幅无意义）；
    - ``amount``：实时值 >= 0 且非 ``None`` 时采用。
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
    """丢弃本线程当前帧快照（落库后/测试用；不承担刷新职责）。"""
    _local.frame = None


def stats() -> dict[str, object]:
    """缓存状态（调试/健康检查用）。"""
    frame = getattr(_local, "frame", None)
    return {
        "active_date": _active_date,
        "frames": _frames,
        "entries": 0 if frame is None else len(frame),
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

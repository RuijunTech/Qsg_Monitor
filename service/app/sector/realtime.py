"""盘中实时缓存：每 tick 更新股票状态，追踪封板状态机。

Provides:
    StockRealtime  — per-stock intraday snapshot dataclass
    RealtimeCache  — update / get / reset interface

Domain rules (CRITICAL):
    * bid_v1 / ask_v1 are in SHARES; read with ``& 0xFFFFFFFF`` for int32 overflow.
    * DATA QUALITY: Shanghai Exchange (.SH) bid_v1/ask_v1 are 100x inflated in raw data.
      Must divide by 100 to get correct share count. Shenzhen (.SZ) values are correct.
    * upper_limit MUST come from tick.upper_limit — never self-calculated.
    * session classification MUST use tick.time, NOT the system clock.
    * Seal state machine (continuous session only, 9:30+):
        NORMAL → FIRST_SEAL → ZHABAN → RE_SEAL
    * Auction (before 9:30): price may be 0; use bid_p1 as price estimate.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto

from ..quote.codes import to_ts_code
from ..quote.models import QuoteTick


# ── session classification ────────────────────────────────────────────────────

def _classify_session(t: str) -> str:
    """Map HH:MM:SS.mmm tick time string to session label.

    Uses tick.time exclusively — no system clock dependency.
    
    Sessions:
    - auction: 09:15-09:30 (opening auction) or 14:57-15:00 (closing auction)
    - continuous: 09:30-11:30, 13:00-14:57 (continuous trading)
    - break: 11:30-13:00 (lunch break)
    """
    ts = t[:8]  # strip milliseconds if present
    if "09:15:00" <= ts < "09:30:00":
        return "auction"  # opening auction
    if "09:30:00" <= ts < "11:30:00":
        return "continuous"
    if "11:30:00" <= ts < "13:00:00":
        return "break"
    if "13:00:00" <= ts < "14:57:00":
        return "continuous"
    if "14:57:00" <= ts < "15:00:01":
        return "auction"  # closing auction
    return "unknown"


# ── seal state machine ────────────────────────────────────────────────────────

class _SealState(Enum):
    NORMAL     = auto()
    FIRST_SEAL = auto()
    ZHABAN     = auto()
    RE_SEAL    = auto()


# ── StockRealtime ─────────────────────────────────────────────────────────────

@dataclass
class StockRealtime:
    """Per-stock intraday snapshot, updated on every tick."""

    ts_code: str
    price: float = 0.0
    pre_close: float = 0.0
    pct_chg_today: float = 0.0
    bid_p1: float = 0.0
    bid_v1: int = 0           # shares, int32-safe
    ask_p1: float = 0.0
    ask_v1: int = 0           # shares, int32-safe
    upper_limit: float = 0.0  # always from tick — never calculated
    high_today: float = 0.0
    is_touched: bool = False
    first_touch_time: str = ""
    first_seal_time: str = ""
    seal_amount: float = 0.0  # 封单金额 = bid_p1 * bid_v1 when sealed
    seal_state: str = "未触板"
    session: str = "unknown"

    # internal state — not part of public repr
    _seal_state: _SealState = field(default=_SealState.NORMAL, repr=False)
    _zhaban_count: int = field(default=0, repr=False)
    _was_sealed: bool = field(default=False, repr=False)

    @property
    def is_sealed(self) -> bool:
        """当前是否封着（首封 / 回封态；炸板后为 False）。

        封板风险页（``/board/seal-risk``）用它决定「炸板率」是否展示——
        炸板模型的 12 维输入全部是封板后特征，炸板后不再可比。
        """
        return self._seal_state in (_SealState.FIRST_SEAL, _SealState.RE_SEAL)

    @property
    def zhaban_count(self) -> int:
        """累计炸板次数（状态机维护）。"""
        return self._zhaban_count


# ── helpers ───────────────────────────────────────────────────────────────────

def _safe_bid_v1(raw: int, ts_code: str) -> int:
    """Apply 0xFFFFFFFF mask and exchange-specific correction.
    
    Data quality issue: Shanghai Exchange (.SH) bid_v1/ask_v1 are 100x inflated.
    - .SH stocks: divide by 100 to get correct share count
    - .SZ stocks: use raw value (already in shares)
    """
    masked = int(raw) & 0xFFFFFFFF
    # Shanghai Exchange: bid_v1 is 100x too large
    if ts_code.endswith('.SH'):
        return masked // 100
    return masked


def _effective_price(price: float, bid_p1: float, session: str) -> float:
    """Return effective price for the current session.
    
    - Auction (09:15-09:30, 14:57-15:00): use bid_p1 as fallback when price is 0 or stale
    - Continuous: use latest trade price
    """
    if session == "auction":
        return bid_p1 if bid_p1 > 0.0 else price
    return price if price > 0.0 else bid_p1


def _pct_chg(price: float, pre_close: float) -> float:
    if pre_close <= 0.0:
        return 0.0
    return (price / pre_close - 1.0) * 100.0


# ── seal state machine update ─────────────────────────────────────────────────

def _update_seal(rt: StockRealtime, sealed_now: bool, tick_time: str) -> None:
    """Advance the seal state machine for one tick (continuous session only)."""
    was = rt._was_sealed

    if sealed_now and not was:
        # transition: unsealed → sealed
        if rt._seal_state == _SealState.NORMAL:
            rt._seal_state = _SealState.FIRST_SEAL
            rt.first_seal_time = tick_time
        elif rt._seal_state == _SealState.ZHABAN:
            rt._seal_state = _SealState.RE_SEAL

    elif not sealed_now and was:
        # transition: sealed → broken
        if rt._seal_state in (_SealState.FIRST_SEAL, _SealState.RE_SEAL):
            rt._seal_state = _SealState.ZHABAN
            rt._zhaban_count += 1

    rt._was_sealed = sealed_now


def _seal_state_label(rt: StockRealtime, is_touched: bool) -> str:
    if rt._seal_state == _SealState.FIRST_SEAL:
        return "首封"
    if rt._seal_state == _SealState.ZHABAN:
        return f"炸板×{rt._zhaban_count}"
    if rt._seal_state == _SealState.RE_SEAL:
        return f"回封(炸{rt._zhaban_count}次)"
    if is_touched:
        return "触板未封"
    return "未触板"


# ── RealtimeCache ─────────────────────────────────────────────────────────────

class RealtimeCache:
    """Intraday per-stock state cache.

    Args:
        float_mv_map: mapping of ts_code → 流通市值 (万元), used for turnover.
    """

    def __init__(self, float_mv_map: dict[str, float]) -> None:
        # float_mv_map is accepted now; amount_today/turnover_today will use it
        # once QuoteTick exposes acc_turover (deferred — QuoteTick Task follow-up).
        self._float_mv = float_mv_map
        self._cache: dict[str, StockRealtime] = {}
        # Cache first valid upper_limit per stock for the day
        self._ul_cache: dict[str, float] = {}

    # ── public API ────────────────────────────────────────────────────────────

    def update(self, tick: QuoteTick) -> StockRealtime:
        """Process one tick and return the updated StockRealtime snapshot."""
        ts = to_ts_code(tick.code)
        rt = self._cache.setdefault(ts, StockRealtime(ts_code=ts))

        self._apply_tick(rt, tick, ts)
        return rt

    def get(self, ts_code: str) -> StockRealtime | None:
        return self._cache.get(ts_code)

    def get_all(self) -> dict[str, StockRealtime]:
        """返回所有已缓存股票的实时状态（只读副本）。"""
        return dict(self._cache)

    def reset(self) -> None:
        """Clear all intraday state (call at daily restart)."""
        self._cache.clear()
        self._ul_cache.clear()

    # ── internals ─────────────────────────────────────────────────────────────

    def _apply_tick(self, rt: StockRealtime, tick: QuoteTick, ts: str) -> None:
        """Write tick fields onto rt and run derived / state-machine logic."""
        # Cache first valid upper_limit from tick (never self-calculate)
        if tick.upper_limit > 0 and ts not in self._ul_cache:
            self._ul_cache[ts] = tick.upper_limit
        ul = self._ul_cache.get(ts, tick.upper_limit)

        bid_v1 = _safe_bid_v1(tick.bid_v1, ts)
        ask_v1 = _safe_bid_v1(tick.ask_v1, ts)
        session = _classify_session(tick.time)  # tick.time ONLY — no system clock
        price = _effective_price(tick.price, tick.bid_p1, session)

        # Write scalar fields
        rt.pre_close   = tick.pre_close
        rt.bid_p1      = tick.bid_p1
        rt.bid_v1      = bid_v1
        rt.ask_p1      = tick.ask_p1
        rt.ask_v1      = ask_v1
        rt.upper_limit = ul
        rt.session     = session
        rt.price       = price
        rt.pct_chg_today = _pct_chg(price, tick.pre_close)
        rt.high_today    = max(rt.high_today, tick.high)

        # Touch detection
        _update_touch(rt, tick, ul, session)

        # Seal state machine (continuous session only)
        if session == "continuous":
            # Intentionally use raw tick.price (not the bid_p1 fallback in rt.price)
            # so that auction-time price=0 can never trigger the seal state machine.
            sealed_now = (tick.price >= ul > 0.0) and (bid_v1 > 0)
            _update_seal(rt, sealed_now, tick.time)
            rt.seal_amount = (tick.bid_p1 * bid_v1
                              if (tick.price >= ul > 0.0) else 0.0)
        else:
            # In auction, report pending bid regardless of seal logic
            rt.seal_amount = tick.bid_p1 * bid_v1

        rt.seal_state = _seal_state_label(rt, rt.is_touched)


def _update_touch(
    rt: StockRealtime,
    tick: QuoteTick,
    ul: float,
    session: str,
) -> None:
    """Mark first touch of upper_limit; uses tick.high for continuous session."""
    if rt.is_touched or ul <= 0.0:
        return
    touched = (
        tick.high >= ul
        if session == "continuous"
        else tick.bid_p1 >= ul
    )
    if touched:
        rt.is_touched = True
        rt.first_touch_time = tick.time

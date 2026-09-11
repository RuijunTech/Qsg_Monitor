"""Tests for service/app/sector/realtime.py — RealtimeCache.

TDD: write tests first, then implement.
"""
import pytest
from app.sector.realtime import RealtimeCache
from app.quote.models import QuoteTick


# ── helpers ───────────────────────────────────────────────────────────────────

def _tick(**kw) -> QuoteTick:
    """Build a QuoteTick with sensible defaults, overridden by kw."""
    base = dict(
        code="000523", time="09:30:00.000",
        price=4.36, pre_close=3.96, open=4.36,
        high=4.36, low=4.00, upper_limit=4.36, lower_limit=3.17,
        recv_idx=1, bid_p1=4.36, bid_v1=20_000_000,
        ask_p1=0.0, ask_v1=0,
    )
    base.update(kw)
    return QuoteTick(**base)


# ── pct_chg ───────────────────────────────────────────────────────────────────

def test_update_sets_pct_chg():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    rt = rc.update(_tick())
    assert rt.pct_chg_today == pytest.approx((4.36 / 3.96 - 1) * 100, rel=1e-3)


# ── seal detection ────────────────────────────────────────────────────────────

def test_update_detects_seal():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    # price >= upper_limit AND bid_v1 > 0 → 封板
    rc.update(_tick(price=4.36, upper_limit=4.36, bid_v1=5_000_000))
    rt = rc.get("000523.SZ")
    assert rt.seal_state == "首封"


def test_zhaban_after_seal():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    # First seal
    rc.update(_tick(price=4.36, upper_limit=4.36, bid_v1=5_000_000,
                    time="09:30:00.000"))
    # Then break (bid_v1=0 and price below upper_limit) → 炸板
    rc.update(_tick(price=4.20, upper_limit=4.36, bid_v1=0,
                    time="09:35:00.000"))
    rt = rc.get("000523.SZ")
    assert rt.seal_state == "炸板×1"


# ── seal_amount ───────────────────────────────────────────────────────────────

def test_seal_amount_calculation():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    rt = rc.update(_tick(bid_p1=4.36, bid_v1=20_000_000))
    assert rt.seal_amount == pytest.approx(4.36 * 20_000_000)


# ── session classification ────────────────────────────────────────────────────

def test_session_classification():
    rc = RealtimeCache(float_mv_map={})
    rt_auction = rc.update(_tick(time="09:20:00.000"))
    assert rt_auction.session == "auction"
    rt_cont = rc.update(_tick(time="09:30:00.000"))
    assert rt_cont.session == "continuous"


# ── bid_v1 int32 overflow handling ────────────────────────────────────────────

def test_bid_v1_int32_overflow():
    """bid_v1 may carry int32 overflow; mask with 0xFFFFFFFF."""
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    # Negative value simulating int32 overflow for a large share count
    overflow_val = -1  # 0xFFFFFFFF after masking = 4294967295
    rt = rc.update(_tick(bid_v1=overflow_val))
    assert rt.bid_v1 == 0xFFFFFFFF


# ── upper_limit must come from tick ──────────────────────────────────────────

def test_upper_limit_from_tick_not_calculated():
    """upper_limit must be stored from tick.upper_limit, never self-calculated."""
    rc = RealtimeCache(float_mv_map={})
    expected_ul = 5.00
    rt = rc.update(_tick(upper_limit=expected_ul))
    assert rt.upper_limit == expected_ul


# ── session uses tick.time, not system clock ─────────────────────────────────

def test_session_uses_tick_time():
    """Session classification must use tick.time, not system clock."""
    rc = RealtimeCache(float_mv_map={})
    # Even if system clock is in continuous session, tick.time governs
    rt = rc.update(_tick(time="11:30:00.000"))
    assert rt.session == "break"


# ── get returns None for unknown code ────────────────────────────────────────

def test_get_returns_none_for_unknown():
    rc = RealtimeCache(float_mv_map={})
    assert rc.get("999999.SZ") is None


# ── reset clears cache ────────────────────────────────────────────────────────

def test_reset_clears_state():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    rc.update(_tick())
    rc.reset()
    assert rc.get("000523.SZ") is None


# ── re-seal after zhaban ──────────────────────────────────────────────────────

def test_re_seal_after_zhaban():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    # 首封
    rc.update(_tick(price=4.36, upper_limit=4.36, bid_v1=5_000_000,
                    time="09:30:00.000"))
    # 炸板
    rc.update(_tick(price=4.20, upper_limit=4.36, bid_v1=0,
                    time="09:35:00.000"))
    # 回封
    rc.update(_tick(price=4.36, upper_limit=4.36, bid_v1=3_000_000,
                    time="09:40:00.000"))
    rt = rc.get("000523.SZ")
    assert rt.seal_state.startswith("回封")


# ── auction price uses bid_p1 when price==0 ──────────────────────────────────

def test_auction_price_uses_bid_p1():
    """During auction, price=0; pct_chg should use bid_p1 as price estimate."""
    rc = RealtimeCache(float_mv_map={})
    rt = rc.update(_tick(time="09:25:00.000", price=0.0, bid_p1=4.20,
                         pre_close=4.00))
    assert rt.price == pytest.approx(4.20)
    assert rt.pct_chg_today == pytest.approx((4.20 / 4.00 - 1) * 100, rel=1e-3)

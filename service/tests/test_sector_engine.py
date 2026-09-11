"""Tests for SectorEngine orchestrator.

TDD: test_process_and_flush + test_get_stock_returns_combined.
"""
from unittest.mock import MagicMock

import pytest

from app.quote.models import QuoteTick
from app.sector.engine import SectorEngine


# ── helpers ───────────────────────────────────────────────────────────────────


def _tick(
    code: str = "000001",
    time: str = "09:30:00.000",
    price: float = 11.7,
    pre_close: float = 11.0,
    bid_p1: float = 0.0,
    bid_v1: int = 0,
    ask_v1: int = 0,
    upper_limit: float = 12.1,
) -> QuoteTick:
    return QuoteTick(
        code=code,
        time=time,
        price=price,
        pre_close=pre_close,
        open=price,
        high=price,
        low=price,
        upper_limit=upper_limit,
        lower_limit=9.9,
        recv_idx=1,
        bid_p1=bid_p1,
        bid_v1=bid_v1,
        ask_p1=0.0,
        ask_v1=ask_v1,
    )


def _make_hist_mock(ts_code: str = "000001.SZ") -> MagicMock:
    m = MagicMock()
    m.ts_code = ts_code
    m.float_mv = 5e5
    m.pct_chg = [1.0] * 5
    m.amount = [1e4] * 5
    m.turnover_rate_f = [1.0] * 5
    m.lu_days = 0
    m.limit_type = ""
    m.pct_chg_1d = 1.0
    m.pct_chg_2d = 2.0
    m.pct_chg_3d = 3.0
    m.pct_chg_5d = 5.0
    m.amount_avg_5d = 1e4
    m.turnover_avg_5d = 1.0
    return m


# ── fixture: pre-wired topic_window ──────────────────────────────────────────


def _make_topic_window(member: str = "000001.SZ") -> MagicMock:
    tw = MagicMock()
    tw.topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {member},
        }
    }
    tw.get_topics_for_stock.return_value = ["000025.KP"]
    tw.get_members.return_value = [member]
    return tw


# ── tests ─────────────────────────────────────────────────────────────────────


def test_process_and_flush():
    """process() + flush() must return dicts with 'indices' and 'rankings'."""
    topic_window = _make_topic_window()
    hist_cache = MagicMock()
    hist_cache.get.return_value = _make_hist_mock()

    engine = SectorEngine(
        topic_window=topic_window,
        hist_cache=hist_cache,
        float_mv_map={},
    )
    engine.process(_tick("000001", price=11.7, pre_close=11.0))
    result = engine.flush()

    assert "indices" in result
    assert "rankings" in result
    assert isinstance(result["indices"], dict)
    assert isinstance(result["rankings"], dict)


def test_flush_contains_computed_index():
    """After a tick, flush() must return the index entry for the dirty topic."""
    topic_window = _make_topic_window("000001.SZ")
    hist_cache = MagicMock()
    hist_cache.get.return_value = _make_hist_mock()

    engine = SectorEngine(
        topic_window=topic_window,
        hist_cache=hist_cache,
        float_mv_map={},
    )
    engine.process(_tick("000001", price=11.7, pre_close=11.0))
    result = engine.flush()

    # The topic was marked dirty, so we expect an index entry
    assert "000025.KP" in result["indices"]
    idx = result["indices"]["000025.KP"]
    assert "value" in idx
    assert "pct_chg" in idx


def test_get_stock_returns_combined():
    """get_stock() returns a dict for any ts_code (hist=None, rt=None is valid)."""
    engine = SectorEngine(
        topic_window=MagicMock(
            topics={},
            get_topics_for_stock=MagicMock(return_value=[]),
            get_members=MagicMock(return_value=[]),
        ),
        hist_cache=MagicMock(get=MagicMock(return_value=None)),
        float_mv_map={},
    )
    info = engine.get_stock("000001.SZ")
    assert isinstance(info, dict)
    assert info["ts_code"] == "000001.SZ"


def test_get_stock_merges_hist_fields():
    """get_stock() populates hist fields when hist_cache returns data."""
    engine = SectorEngine(
        topic_window=MagicMock(
            topics={},
            get_topics_for_stock=MagicMock(return_value=[]),
            get_members=MagicMock(return_value=[]),
        ),
        hist_cache=MagicMock(get=MagicMock(return_value=_make_hist_mock("000001.SZ"))),
        float_mv_map={},
    )
    info = engine.get_stock("000001.SZ")
    assert info["float_mv"] == 5e5
    assert info["lu_days"] == 0
    assert info["pct_chg_1d"] == 1.0


def test_get_stock_merges_realtime_fields():
    """get_stock() populates rt fields after a process() call."""
    topic_window = MagicMock(
        topics={},
        get_topics_for_stock=MagicMock(return_value=[]),
        get_members=MagicMock(return_value=[]),
    )
    engine = SectorEngine(
        topic_window=topic_window,
        hist_cache=MagicMock(get=MagicMock(return_value=None)),
        float_mv_map={},
    )
    engine.process(_tick("000001", price=11.7, pre_close=11.0))
    info = engine.get_stock("000001.SZ")
    assert "price" in info
    assert abs(info["price"] - 11.7) < 1e-6


def test_flush_empty_when_no_ticks():
    """flush() returns empty indices when no ticks were processed."""
    topic_window = _make_topic_window()
    engine = SectorEngine(
        topic_window=topic_window,
        hist_cache=MagicMock(get=MagicMock(return_value=None)),
        float_mv_map={},
    )
    result = engine.flush()
    assert result["indices"] == {}
    assert result["rankings"] == {}


def test_flush_rankings_populated():
    """flush() rankings must be a list of scored dicts for the dirty topic."""
    topic_window = _make_topic_window("000001.SZ")
    hist_cache = MagicMock()
    hist_cache.get.return_value = _make_hist_mock()

    engine = SectorEngine(
        topic_window=topic_window,
        hist_cache=hist_cache,
        float_mv_map={},
    )
    engine.process(_tick("000001", price=11.7, pre_close=11.0))
    result = engine.flush()

    ranking = result["rankings"].get("000025.KP")
    assert ranking is not None
    assert isinstance(ranking, list)
    assert len(ranking) >= 1
    assert "score" in ranking[0]
    assert "rank" in ranking[0]

"""Tests for service/app/sector/hist_cache.py.

All tests use mocks — no real network calls are made.
"""
import pytest
from unittest.mock import MagicMock
from app.sector.hist_cache import HistCache, StockHist


# ── helpers ──────────────────────────────────────────────────────────────────

def _make_daily(ts_code, date, pct_chg, amount):
    return {"ts_code": ts_code, "trade_date": date,
            "pct_chg": pct_chg, "amount": amount}


def _make_basic(ts_code, date, turnover_rate_f, circ_mv):
    return {"ts_code": ts_code, "trade_date": date,
            "turnover_rate_f": turnover_rate_f, "circ_mv": circ_mv}


def _make_limit(ts_code, limit_times, limit):
    return {"ts_code": ts_code, "limit_times": limit_times, "limit": limit}


# ── test_build_aggregates_5_days ──────────────────────────────────────────────

def test_build_aggregates_5_days():
    client = MagicMock()
    dates = ["20260910", "20260909", "20260908", "20260907", "20260904"]

    # daily: 5日分データ
    daily_responses = []
    for i, d in enumerate(dates):
        daily_responses.append([
            _make_daily("000523.SZ", d, float(i + 1), float((i + 1) * 1000))
        ])

    # daily_basic
    basic_responses = []
    for i, d in enumerate(dates):
        basic_responses.append([
            _make_basic("000523.SZ", d, float(i + 0.5), 78000.0)
        ])

    # limit_list_d (昨日)
    limit_response = [_make_limit("000523.SZ", 2, "U")]

    client.fetch.side_effect = (
        daily_responses + basic_responses + [limit_response]
    )

    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000523.SZ")

    assert h is not None
    assert isinstance(h, StockHist)
    assert len(h.pct_chg) == 5
    # D-1 = dates[0] (20260910) 基准，pct_chg[0] = 1.0
    assert h.pct_chg[0] == pytest.approx(1.0)
    assert h.lu_days == 2
    assert h.limit_type == "U"
    assert h.float_mv == pytest.approx(78000.0)


# ── test_pct_chg_derived_fields ───────────────────────────────────────────────

def test_pct_chg_derived_fields():
    """累计收益率计算验证（复利）。"""
    client = MagicMock()
    dates = ["20260910", "20260909", "20260908", "20260907", "20260904"]
    # 各日 pct_chg: 10, 5, 3, 2, 1
    pcts = [10.0, 5.0, 3.0, 2.0, 1.0]

    daily_responses = []
    for i, d in enumerate(dates):
        daily_responses.append([
            _make_daily("000523.SZ", d, pcts[i], 1000.0)
        ])

    basic_responses = [
        [_make_basic("000523.SZ", d, 1.0, 50000.0)] for d in dates
    ]

    client.fetch.side_effect = daily_responses + basic_responses + [[]]

    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000523.SZ")

    assert h is not None
    assert h.pct_chg_1d == pytest.approx(10.0)
    # 2日累计: (1.10 * 1.05 - 1) * 100
    assert h.pct_chg_2d == pytest.approx((1.10 * 1.05 - 1) * 100, rel=1e-3)
    # 3日累计: (1.10 * 1.05 * 1.03 - 1) * 100
    assert h.pct_chg_3d == pytest.approx((1.10 * 1.05 * 1.03 - 1) * 100, rel=1e-3)
    # 5日累计: compound all 5
    expected_5d = (1.10 * 1.05 * 1.03 * 1.02 * 1.01 - 1) * 100
    assert h.pct_chg_5d == pytest.approx(expected_5d, rel=1e-3)


# ── test_get_missing ──────────────────────────────────────────────────────────

def test_get_missing_returns_none():
    """get() 对不存在的 ts_code 应返回 None。"""
    client = MagicMock()
    dates = ["20260910"]
    client.fetch.side_effect = [
        [_make_daily("000001.SZ", "20260910", 1.0, 500.0)],   # daily
        [_make_basic("000001.SZ", "20260910", 2.0, 10000.0)], # daily_basic
        [],                                                      # limit_list_d
    ]
    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    assert cache.get("999999.SZ") is None


# ── test_no_limit_data ────────────────────────────────────────────────────────

def test_no_limit_data_defaults_to_empty():
    """无涨停板数据时 lu_days=0, limit_type=''。"""
    client = MagicMock()
    dates = ["20260910"]
    client.fetch.side_effect = [
        [_make_daily("000001.SZ", "20260910", 2.5, 800.0)],
        [_make_basic("000001.SZ", "20260910", 1.5, 20000.0)],
        [],  # 空 limit_list_d
    ]
    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000001.SZ")
    assert h is not None
    assert h.lu_days == 0
    assert h.limit_type == ""


# ── test_amount_avg_5d ────────────────────────────────────────────────────────

def test_amount_avg_5d():
    """amount_avg_5d 应为5日成交额均值。"""
    client = MagicMock()
    dates = ["20260910", "20260909", "20260908", "20260907", "20260904"]
    amounts = [1000.0, 2000.0, 3000.0, 4000.0, 5000.0]

    daily_responses = [
        [_make_daily("000001.SZ", d, 1.0, amounts[i])]
        for i, d in enumerate(dates)
    ]
    basic_responses = [
        [_make_basic("000001.SZ", d, 1.0, 10000.0)] for d in dates
    ]
    client.fetch.side_effect = daily_responses + basic_responses + [[]]

    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000001.SZ")
    assert h is not None
    assert h.amount_avg_5d == pytest.approx(sum(amounts) / 5)


# ── test_null_fields_are_treated_as_zero ──────────────────────────────────────

def test_null_fields_are_treated_as_zero():
    """daily/basic 字段为 null 时按 0 处理，不抛 float(None)。"""
    client = MagicMock()
    dates = ["20260910", "20260909"]
    client.fetch.side_effect = [
        [_make_daily("000001.SZ", "20260910", None, None)],
        [_make_daily("000001.SZ", "20260909", None, None)],  # limit_date：prev_amount 也缺失
        [_make_basic("000001.SZ", "20260910", None, None)],
        [_make_basic("000001.SZ", "20260909", 1.0, 10000.0)],
        [],
    ]
    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000001.SZ")
    assert h is not None
    assert h.pct_chg == [0.0, 0.0]
    assert h.amount == [0.0, 0.0]
    assert h.turnover_rate_f == [0.0, 1.0]
    assert h.prev_amount == 0.0

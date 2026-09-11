"""Tests for ScoringEngine — 12-dimension sector leader ranking.

TDD: tests written before implementation.
"""
import pytest
from unittest.mock import MagicMock
from app.sector.scoring import ScoringEngine, DEFAULT_WEIGHTS
from app.sector.hist_cache import StockHist
from app.sector.realtime import StockRealtime


# ── fixtures ──────────────────────────────────────────────────────────────────

def _hist(
    ts_code: str,
    lu_days: int = 0,
    pct_1d: float = 0.0,
    pct_3d: float = 0.0,
    pct_5d: float = 0.0,
    amount_avg: float = 1e6,
    float_mv: float = 1e8,
) -> StockHist:
    return StockHist(
        ts_code=ts_code,
        float_mv=float_mv,
        pct_chg=[pct_1d, 0.0, 0.0, 0.0, 0.0],
        amount=[amount_avg] * 5,
        turnover_rate_f=[1.0] * 5,
        lu_days=lu_days,
        limit_type="U" if lu_days > 0 else "",
    )


def _rt(
    ts_code: str,
    pct_today: float = 0.0,
    seal_state: str = "未触板",
    seal_amount: float = 0.0,
    first_touch_time: str = "",
) -> MagicMock:
    rt = MagicMock(spec=StockRealtime)
    rt.ts_code = ts_code
    rt.pct_chg_today = pct_today
    rt.amount_today = 1e4
    rt.turnover_today = 1.0
    rt.seal_state = seal_state
    rt.seal_amount = seal_amount
    rt.first_touch_time = first_touch_time
    return rt


# ── tests ─────────────────────────────────────────────────────────────────────

def test_higher_pct_ranks_first():
    """涨幅高的股票排名更靠前（其他条件相同）。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect = lambda ts: {
        "A.SZ": _rt("A.SZ", pct_today=10.0),
        "B.SZ": _rt("B.SZ", pct_today=5.0),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", ["A.SZ", "B.SZ"])
    assert rankings[0]["ts_code"] == "A.SZ"
    assert rankings[0]["rank"] == 1


def test_seal_state_score():
    """封板状态影响评分：首封 > 炸板。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect = lambda ts: {
        "SEAL.SZ":   _rt("SEAL.SZ",   pct_today=10.0, seal_state="首封",   seal_amount=1e8),
        "ZHABAN.SZ": _rt("ZHABAN.SZ", pct_today=10.0, seal_state="炸板×1", seal_amount=0.0),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", ["SEAL.SZ", "ZHABAN.SZ"])
    assert rankings[0]["ts_code"] == "SEAL.SZ"


def test_weights_can_be_updated():
    """权重可以动态更新。"""
    engine = ScoringEngine(hist_cache=MagicMock(), rt_cache=MagicMock())
    new_w = {**DEFAULT_WEIGHTS, "D1_pct_today": 5.0}
    engine.set_weights(new_w)
    assert engine._weights["D1_pct_today"] == 5.0


def test_auction_score_uses_bid_p1():
    """竞价期间用 bid_p1 估算涨幅排名。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect = lambda ts: {
        "A.SZ": MagicMock(
            ts_code="A.SZ", price=0.0, pre_close=10.0, bid_p1=11.0, bid_v1=5000000,
            ask_v1=1000000, upper_limit=11.0, pct_chg_today=10.0,
            seal_state="未触板", seal_amount=11.0 * 5000000,
            first_touch_time="09:20:00.000", amount_today=0.0, turnover_today=0.0,
            lu_days=0,
        ),
        "B.SZ": MagicMock(
            ts_code="B.SZ", price=0.0, pre_close=10.0, bid_p1=10.5, bid_v1=1000000,
            ask_v1=2000000, upper_limit=11.0, pct_chg_today=5.0,
            seal_state="未触板", seal_amount=0.0,
            first_touch_time="", amount_today=0.0, turnover_today=0.0,
            lu_days=0,
        ),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000207.KP", ["A.SZ", "B.SZ"])
    assert rankings[0]["ts_code"] == "A.SZ"


def test_returns_all_members_in_result():
    """结果列表包含所有成分股。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    members = ["A.SZ", "B.SZ", "C.SZ"]
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect = lambda ts: _rt(ts)

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", members)
    assert len(rankings) == 3
    ts_codes = {r["ts_code"] for r in rankings}
    assert ts_codes == set(members)


def test_rank_field_is_sequential():
    """rank 字段从1开始连续递增。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    members = ["A.SZ", "B.SZ", "C.SZ"]
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect = lambda ts: _rt(ts)

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", members)
    ranks = [r["rank"] for r in rankings]
    assert ranks == [1, 2, 3]


def test_smaller_float_mv_ranks_higher_when_equal_else():
    """流通市值更小的股票应获得更高的 D12_mv_inv 分数。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()

    # 设置 pct_today 相同，仅 float_mv 不同
    hist_cache.get.side_effect = lambda ts: {
        "SMALL.SZ": _hist("SMALL.SZ", float_mv=1e7),   # 小盘
        "LARGE.SZ": _hist("LARGE.SZ", float_mv=1e10),  # 大盘
    }[ts]
    # 所有其他维度都一样 → D12_mv_inv 是唯一区分项
    rt_cache.get.side_effect = lambda ts: _rt(ts)

    # 只保留 D12 权重为非零，其余=0
    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    only_mv_weights = {k: 0.0 for k in DEFAULT_WEIGHTS}
    only_mv_weights["D12_mv_inv"] = 1.0
    engine.set_weights(only_mv_weights)

    rankings = engine.score_sector("000025.KP", ["SMALL.SZ", "LARGE.SZ"])
    assert rankings[0]["ts_code"] == "SMALL.SZ"


def test_touch_time_early_ranks_higher():
    """首次触板时间越早，D5_touch_time 分越高。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect = lambda ts: {
        "EARLY.SZ": _rt("EARLY.SZ", first_touch_time="09:31:00.000"),
        "LATE.SZ":  _rt("LATE.SZ",  first_touch_time="14:00:00.000"),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    only_time_weights = {k: 0.0 for k in DEFAULT_WEIGHTS}
    only_time_weights["D5_touch_time"] = 1.0
    engine.set_weights(only_time_weights)

    rankings = engine.score_sector("000025.KP", ["EARLY.SZ", "LATE.SZ"])
    assert rankings[0]["ts_code"] == "EARLY.SZ"


def test_amount_trend_flat_returns_half():
    """成交量完全不变时，趋势应为 0（归一化后 0.5）。"""
    from app.sector.scoring import _amount_trend
    result = _amount_trend([1000.0, 1000.0, 1000.0, 1000.0, 1000.0])
    assert result == 0.0


def test_amount_trend_increasing():
    """成交量单调递增时，趋势应为正数。"""
    from app.sector.scoring import _amount_trend
    result = _amount_trend([1.0, 2.0, 3.0, 4.0, 5.0])
    assert result > 0.0


def test_amount_trend_decreasing():
    """成交量单调递减时，趋势应为负数。"""
    from app.sector.scoring import _amount_trend
    result = _amount_trend([5.0, 4.0, 3.0, 2.0, 1.0])
    assert result < 0.0


def test_default_weights_all_present():
    """DEFAULT_WEIGHTS 应包含全部 12 个维度键。"""
    assert len(DEFAULT_WEIGHTS) == 12
    expected_keys = {
        "D1_pct_today", "D2_amount_today", "D3_turnover",
        "D4_seal_amount", "D5_touch_time", "D6_seal_state",
        "D7_lu_days", "D8_pct_1d", "D9_pct_3d", "D10_pct_5d",
        "D11_amount_trend", "D12_mv_inv",
    }
    assert set(DEFAULT_WEIGHTS.keys()) == expected_keys


def test_none_hist_and_rt_handled_gracefully():
    """hist/rt 均为 None 时不抛异常，仍返回结果。"""
    hist_cache = MagicMock()
    rt_cache = MagicMock()
    hist_cache.get.return_value = None
    rt_cache.get.return_value = None

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", ["X.SZ", "Y.SZ"])
    assert len(rankings) == 2

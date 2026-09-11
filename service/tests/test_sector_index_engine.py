"""Tests for IndexEngine — dirty-flag equal-weight index (昨收 base=1.000)."""
import pytest
from unittest.mock import MagicMock
from app.sector.index_engine import IndexEngine


# ── helpers ───────────────────────────────────────────────────────────────────


def _make_rt(ts_code, price, pre_close, bid_p1=0.0, session="continuous"):
    rt = MagicMock()
    rt.ts_code = ts_code
    rt.price = price
    rt.pre_close = pre_close
    rt.bid_p1 = bid_p1
    rt.session = session
    return rt


def _make_engine(topics_dict, rt_map):
    """Build IndexEngine with mocked TopicWindow and RealtimeCache."""
    topic_window = MagicMock()
    topic_window.topics = topics_dict

    rt_cache = MagicMock()
    rt_cache.get.side_effect = rt_map.get

    return IndexEngine(topic_window=topic_window, rt_cache=rt_cache)


# ── test cases ────────────────────────────────────────────────────────────────


def test_compute_equal_weight_index():
    """두 성분주 등가 가중 지수 계산: (11/10 + 10.5/10) / 2 = 1.075."""
    topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {"000001.SZ", "000002.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt("000001.SZ", price=11.0, pre_close=10.0),
        "000002.SZ": _make_rt("000002.SZ", price=10.5, pre_close=10.0),
    }
    engine = _make_engine(topics, rt_map)
    engine.tick("000001.SZ")
    result = engine.compute_all()

    idx = result["000025.KP"]
    assert idx["value"] == pytest.approx(1.075, rel=1e-3)
    assert idx["pct_chg"] == pytest.approx(7.5, rel=1e-3)
    assert idx["active_n"] == 2


def test_auction_uses_bid_p1():
    """集合竞价: price=0 时应使用 bid_p1 计算指数。"""
    topics = {
        "000207.KP": {
            "name": "金属铜",
            "active": True,
            "members": {"000001.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt(
            "000001.SZ", price=0.0, pre_close=10.0, bid_p1=11.0, session="auction"
        )
    }
    engine = _make_engine(topics, rt_map)
    engine.tick("000001.SZ")
    result = engine.compute_all()

    assert result["000207.KP"]["value"] == pytest.approx(1.1, rel=1e-3)


def test_inactive_topic_not_updated():
    """非活跃题材不参与 compute_all 更新，结果不含该 ts_code。"""
    topics = {
        "999999.KP": {
            "name": "旧题材",
            "active": False,
            "members": {"000001.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt("000001.SZ", price=11.0, pre_close=10.0)
    }
    engine = _make_engine(topics, rt_map)
    engine.tick("000001.SZ")
    result = engine.compute_all()

    assert "999999.KP" not in result


def test_dirty_flag_cleared_after_compute():
    """compute_all 之后 dirty 标志应清空，第二次调用返回空 dict。"""
    topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {"000001.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt("000001.SZ", price=11.0, pre_close=10.0)
    }
    engine = _make_engine(topics, rt_map)
    engine.tick("000001.SZ")
    engine.compute_all()          # first call clears dirty
    second = engine.compute_all() # no new ticks — should be empty

    assert second == {}


def test_get_index_returns_last_computed():
    """get_index 返回最近一次 compute_all 缓存的结果。"""
    topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {"000001.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt("000001.SZ", price=12.0, pre_close=10.0)
    }
    engine = _make_engine(topics, rt_map)
    engine.tick("000001.SZ")
    engine.compute_all()

    cached = engine.get_index("000025.KP")
    assert cached is not None
    assert cached["value"] == pytest.approx(1.2, rel=1e-3)


def test_no_tick_no_compute():
    """没有 tick 时，compute_all 应返回空 dict（nothing is dirty）。"""
    topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {"000001.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt("000001.SZ", price=11.0, pre_close=10.0)
    }
    engine = _make_engine(topics, rt_map)
    result = engine.compute_all()

    assert result == {}


def test_member_with_zero_pre_close_skipped():
    """昨收为 0 的成分股应跳过，不影响其他成分股的计算。"""
    topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {"000001.SZ", "000003.SZ"},
        }
    }
    rt_map = {
        "000001.SZ": _make_rt("000001.SZ", price=11.0, pre_close=10.0),
        "000003.SZ": _make_rt("000003.SZ", price=11.0, pre_close=0.0),  # invalid
    }
    engine = _make_engine(topics, rt_map)
    engine.tick("000001.SZ")
    result = engine.compute_all()

    # Only 000001.SZ contributes: 11/10 = 1.1
    assert result["000025.KP"]["value"] == pytest.approx(1.1, rel=1e-3)
    assert result["000025.KP"]["active_n"] == 1


def test_tick_unknown_stock_ignored():
    """对未知股票调用 tick 不应报错，也不产生任何脏标记。"""
    topics = {
        "000025.KP": {
            "name": "AI硬件",
            "active": True,
            "members": {"000001.SZ"},
        }
    }
    rt_map = {}
    engine = _make_engine(topics, rt_map)
    engine.tick("999888.SZ")  # not in any topic
    result = engine.compute_all()

    assert result == {}

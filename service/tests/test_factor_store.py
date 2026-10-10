"""factor_store 单元测试：最新值覆盖语义 / 字段取值 / 过滤 / 清空。"""

import app.market.factor_store as fs


def _sig(name: str, symbol: str, values: list[list]) -> dict:
    return {"name": name, "symbol": symbol, "ts": 1, "ts_event": 1, "signal_type": "TimeSeries", "values": values}


def setup_function(_func):
    fs.clear()


def test_update_and_get_latest_overwrites():
    assert fs.update_factors([_sig("limit_up_time", "600000.SH", [["value", 1.0]])]) == 1
    # 同键后到覆盖
    fs.update_factors([_sig("limit_up_time", "600000.SH", [["value", 2.0]])])
    assert fs.get_value("limit_up_time", "600000.SH", "value") == 2.0
    assert len(fs.factors_for()) == 1


def test_snapshot_generation_advances_on_update_and_clear():
    _, start = fs.factors_snapshot()

    assert fs.update_factors([_sig("a", "X", [["value", 1.0]])]) == 1
    frames, updated = fs.factors_snapshot()
    assert len(frames) == 1
    assert updated == start + 1

    fs.clear()
    frames, cleared = fs.factors_snapshot()
    assert frames == []
    assert cleared == updated + 1


def test_update_skips_incomplete_rows():
    assert fs.update_factors([{"name": "", "symbol": "X"}, {"name": "a", "symbol": ""}]) == 0
    assert fs.factors_for() == []


def test_get_value_missing_cases():
    assert fs.get_value("nope", "X", "value") is None
    fs.update_factors([_sig("a", "X", [["value", 3.0], ["other", 4.0]])])
    assert fs.get_value("a", "X", "value") == 3.0
    assert fs.get_value("a", "X", "other") == 4.0
    assert fs.get_value("a", "X", "absent") is None


def test_get_value_non_numeric_returns_none():
    fs.update_factors([_sig("a", "X", [["value", "not-a-number"]])])
    assert fs.get_value("a", "X", "value") is None


def test_factors_for_filters():
    fs.update_factors(
        [
            _sig("a", "X", [["value", 1.0]]),
            _sig("a", "Y", [["value", 2.0]]),
            _sig("b", "X", [["value", 3.0]]),
        ]
    )
    assert len(fs.factors_for()) == 3
    assert [s["symbol"] for s in fs.factors_for(name="a")] == ["X", "Y"]
    assert [s["name"] for s in fs.factors_for(symbol="X")] == ["a", "b"]
    assert fs.factors_for(name="a", symbol="X")[0]["values"][0][1] == 1.0
    assert fs.factors_for(name="nope") == []


def test_clear():
    fs.update_factors([_sig("a", "X", [["value", 1.0]])])
    fs.clear()
    assert fs.factors_for() == []
    assert fs.get_factor("a", "X") is None


def test_invalid_update_does_not_advance_generation():
    _, before = fs.factors_snapshot()

    assert fs.update_factors([{"name": "", "symbol": "X"}]) == 0
    assert fs.factors_snapshot()[1] == before


def test_factor_signals_covers_eight():
    assert fs.FACTOR_SIGNALS == frozenset(
        {
            "limit_up_time",
            "limit_up_amount",
            "limit_up_cancel",
            "limit_up_strength",
            "limit_up_jump",
            "limit_up_momentum",
            "auction_metrics_0920",
            "tw_active_order_flow_decay10m",
        }
    )

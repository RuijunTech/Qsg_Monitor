"""signal_update 单元测试（封板事件 → 快照更新）。"""

from app.market import state as market_state
from app.market.signal_update import apply_signals


def _seal_sig(symbol, event_code, first_seal_time, zhaban_count, is_one_word):
    return {
        "name": "seal",
        "symbol": symbol,
        "ts": 34_260_000_000_000,
        "values": [
            ["value", event_code],
            ["first_seal_time", first_seal_time],
            ["zhaban_count", zhaban_count],
            ["is_one_word", is_one_word],
        ],
    }


def test_first_seal_updates_snapshot():
    market_state.tick_cache.reset()
    stats = apply_signals([_seal_sig("600000.SH", 1.0, 34_260_000_000_000, 0.0, 1.0)])
    assert stats == {"seal": 1}

    snap = market_state.tick_cache.get("600000.SH")
    assert snap is not None
    assert snap.is_sealed is True
    assert snap.seal_state == "首封"
    assert snap.first_seal_time == "09:31:00"
    assert snap.is_one_word is True


def test_zhaban_then_reseal():
    market_state.tick_cache.reset()
    # 首封 → 炸板 → 回封
    apply_signals([_seal_sig("600000.SH", 1.0, 34_260_000_000_000, 0.0, 0.0)])
    apply_signals([_seal_sig("600000.SH", 2.0, 34_260_000_000_000, 1.0, 0.0)])
    apply_signals([_seal_sig("600000.SH", 3.0, 34_260_000_000_000, 1.0, 0.0)])

    snap = market_state.tick_cache.get("600000.SH")
    assert snap.is_sealed is True
    assert snap.seal_state == "回封(炸1次)"
    assert snap.zhaban_count == 1
    # first_seal_time 保持首封时刻不变
    assert snap.first_seal_time == "09:31:00"


def test_kline_signal_ignored():
    """K线信号不经过 apply_signals（落库由 persist_signals 负责），不应计数。"""
    market_state.tick_cache.reset()
    sig = {"name": "kline_1min", "symbol": "600000.SH", "ts": 1, "values": [["value", 10.0]]}
    stats = apply_signals([sig])
    assert stats == {"seal": 0}
    assert market_state.tick_cache.get("600000.SH") is None

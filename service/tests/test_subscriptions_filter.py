"""订阅过滤纯函数测试（表驱动）。"""

from app.ingress.records import SignalRecord, StrategyRecord
from app.subscriptions.filter import match
from app.subscriptions.models import Subscription, SubscriptionFilter


def make_sub(**kwargs) -> Subscription:
    return Subscription(
        tenant_id="t",
        user_id="u",
        name="s",
        filter=SubscriptionFilter(**kwargs),
    )


def sig(signal_id="pct_change", symbol="600000.SH", score=0.10) -> SignalRecord:
    return SignalRecord(signal_id=signal_id, symbol=symbol, timestamp=1, score=score)


def strat(strategy_id="first_board", symbol="600000.SH", score=0.10) -> StrategyRecord:
    return StrategyRecord(strategy_id=strategy_id, symbol=symbol, timestamp=1, score=score)


def test_all_none_matches():
    sub = make_sub()
    assert match(sig(), sub) is True
    assert match(strat(), sub) is True


def test_kind_filter():
    sub = make_sub(record_kinds={"signal"})
    assert match(sig(), sub) is True
    assert match(strat(), sub) is False


def test_signal_id_whitelist():
    sub = make_sub(signal_ids=["pct_change"])
    assert match(sig("pct_change"), sub) is True
    assert match(sig("turnover_norm"), sub) is False


def test_symbol_filter():
    sub = make_sub(symbols=["600000.SH"])
    assert match(sig(symbol="600000.SH"), sub) is True
    assert match(sig(symbol="000001.SZ"), sub) is False


def test_min_score():
    sub = make_sub(min_score=0.08)
    assert match(sig(score=0.10), sub) is True
    assert match(sig(score=0.05), sub) is False


def test_and_semantics():
    sub = make_sub(signal_ids=["pct_change"], symbols=["600000.SH"], min_score=0.08)
    assert match(sig("pct_change", "600000.SH", 0.10), sub) is True
    assert match(sig("pct_change", "000001.SZ", 0.10), sub) is False  # symbol 不匹配
    assert match(sig("turnover_norm", "600000.SH", 0.10), sub) is False  # id 不匹配
    assert match(sig("pct_change", "600000.SH", 0.05), sub) is False  # 低于阈值


def test_strategy_id_whitelist():
    sub = make_sub(strategy_ids=["first_board"], record_kinds={"strategy"})
    assert match(strat("first_board"), sub) is True
    assert match(strat("other"), sub) is False

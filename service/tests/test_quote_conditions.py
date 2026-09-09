from app.quote.conditions import QuoteConditionEngine, PCT_CHANGE_THRESHOLD
from app.quote.models import QuoteTick, AlertKind


def _tick(**kw):
    base = dict(code="000523", time="10:00:00.000", price=4.36, pre_close=3.96,
               open=4.36, high=4.36, low=4.30, upper_limit=4.36,
               lower_limit=3.17, recv_idx=1)
    base.update(kw)
    return QuoteTick(**base)


def test_pct_change_hit_above_8pct():
    engine = QuoteConditionEngine()
    alerts = engine.evaluate(_tick(code="000019", price=8.46, pre_close=7.69,
                                   open=7.50, upper_limit=8.46))
    kinds = {a.kind for a in alerts}
    assert AlertKind.PCT_CHANGE in kinds


def test_pct_change_near_miss_not_hit():
    engine = QuoteConditionEngine()
    # 5.5% < 8%
    alerts = engine.evaluate(_tick(code="000338", price=28.08, pre_close=26.61,
                                   open=27.00, upper_limit=29.27))
    assert all(a.kind != AlertKind.PCT_CHANGE for a in alerts)


def test_open_board_hit_when_open_ge_uplimit():
    engine = QuoteConditionEngine()
    alerts = engine.evaluate(_tick(code="000912", price=5.20, pre_close=4.73,
                                   open=5.20, upper_limit=5.20))
    assert AlertKind.OPEN_BOARD in {a.kind for a in alerts}


def test_condition_reported_once_per_day():
    engine = QuoteConditionEngine()
    t = _tick(code="000019", price=8.46, pre_close=7.69, open=7.50, upper_limit=8.46)
    first = engine.evaluate(t)
    second = engine.evaluate(t)
    assert AlertKind.PCT_CHANGE in {a.kind for a in first}
    assert all(a.kind != AlertKind.PCT_CHANGE for a in second)


def test_consecutive_board_hit_uses_prev_limit_up():
    # 000019 昨日涨停 1 板；今日 price>=upper_limit → 触板 → 二板
    engine = QuoteConditionEngine(prev_limit_up={"000019.SZ": 1})
    alerts = engine.evaluate(_tick(code="000019", price=8.46, pre_close=7.69,
                                   open=7.50, upper_limit=8.46))
    consec = [a for a in alerts if a.kind == AlertKind.CONSECUTIVE]
    assert consec and consec[0].limit_times == 2


def test_consecutive_not_hit_without_prev_limit():
    engine = QuoteConditionEngine(prev_limit_up={})
    alerts = engine.evaluate(_tick(code="000019", price=8.46, pre_close=7.69,
                                   open=7.50, upper_limit=8.46))
    assert all(a.kind != AlertKind.CONSECUTIVE for a in alerts)


def test_reset_clears_state():
    engine = QuoteConditionEngine()
    t = _tick(code="000019", price=8.46, pre_close=7.69, open=7.50, upper_limit=8.46)
    engine.evaluate(t)
    engine.reset()
    again = engine.evaluate(t)
    assert AlertKind.PCT_CHANGE in {a.kind for a in again}


def test_threshold_constant():
    assert PCT_CHANGE_THRESHOLD == 0.08

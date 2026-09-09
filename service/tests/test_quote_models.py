from app.quote.models import QuoteTick, QuoteAlert, AlertKind


def test_quote_tick_construction():
    tick = QuoteTick(
        code="000523", time="10:47:03.000", price=4.36, pre_close=3.96,
        open=4.36, high=4.36, low=4.30, upper_limit=4.36, lower_limit=3.17,
        recv_idx=1,
    )
    assert tick.code == "000523"
    assert tick.price == 4.36


def test_quote_alert_defaults_limit_times_zero():
    alert = QuoteAlert(
        code="000523", kind=AlertKind.PCT_CHANGE, price=4.36, pct=0.101, time="10:47:03.000"
    )
    assert alert.limit_times == 0
    assert alert.kind == AlertKind.PCT_CHANGE
    assert alert.kind.value == "pct_change_8"

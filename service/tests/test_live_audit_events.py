"""触板/炸板状态机（`classify_tick`）单测。

口径（见 `app.audit.live_audit` 模块 docstring）：

- 窗口 ``[start_time, end_time)``，默认 09:30:00~14:57:00（竞价两头排除）；
- ``price >= ul - 1e-6`` → first_touch；
- 触板后首次 ``price < ul - 1e-6`` → first_break（**不看 bid_v1**）；
- 炸板后 latch DONE，再触板/再炸板都不再产出。
"""

from app.audit.live_audit import (
    PHASE_DONE,
    PHASE_IDLE,
    PHASE_TOUCHED,
    classify_tick,
)

START = "09:30:00"
END = "14:57:00"


def _step(phase, price, ul=11.0, tick_time="09:31:00.000"):
    return classify_tick(
        phase=phase,
        price=price,
        upper_limit=ul,
        tick_time=tick_time,
        start_time=START,
        end_time=END,
    )


def test_first_touch_then_first_break_then_latched():
    assert _step(PHASE_IDLE, 10.50) == (PHASE_IDLE, None)

    phase, kind = _step(PHASE_IDLE, 11.0)
    assert (phase, kind) == (PHASE_TOUCHED, "touch")

    # 触板后仍在涨停价：不出事件
    assert _step(phase, 11.0, tick_time="09:31:01.000") == (PHASE_TOUCHED, None)

    phase, kind = _step(phase, 10.99, tick_time="09:31:02.000")
    assert (phase, kind) == (PHASE_DONE, "break")

    # latch DONE：再触板、再炸板都不记
    assert _step(phase, 11.0, tick_time="09:31:03.000") == (PHASE_DONE, None)
    assert _step(phase, 10.50, tick_time="09:31:04.000") == (PHASE_DONE, None)


def test_never_sealed_still_gets_first_break():
    """B 口径：没有封住（bid_v1=0）也算，只要触板后价格跌破涨停价。"""
    phase, kind = _step(PHASE_IDLE, 11.0, tick_time="09:45:00.000")
    assert (phase, kind) == (PHASE_TOUCHED, "touch")
    phase, kind = _step(phase, 10.99, tick_time="09:45:01.000")
    assert (phase, kind) == (PHASE_DONE, "break")


def test_hold_limit_to_close_has_no_break():
    phase, kind = _step(PHASE_IDLE, 11.0)
    assert kind == "touch"
    for ts in ("10:00:00.000", "14:56:59.000"):
        phase, kind = _step(phase, 11.0, tick_time=ts)
        assert (phase, kind) == (PHASE_TOUCHED, None)


def test_window_excludes_both_auctions():
    assert _step(PHASE_IDLE, 11.0, tick_time="09:29:59.999") == (PHASE_IDLE, None)
    assert _step(PHASE_IDLE, 11.0, tick_time="14:57:00") == (PHASE_IDLE, None)
    assert _step(PHASE_IDLE, 11.0, tick_time="14:57:00.000") == (PHASE_IDLE, None)
    # 已触板的票在窗外跌破：也不记炸板（收盘竞价排除）
    assert _step(PHASE_TOUCHED, 10.50, tick_time="14:57:01.000") == (PHASE_TOUCHED, None)


def test_dirty_ticks_ignored():
    assert _step(PHASE_IDLE, 0.0) == (PHASE_IDLE, None)
    assert _step(PHASE_IDLE, None) == (PHASE_IDLE, None)
    assert _step(PHASE_IDLE, 11.0, ul=0.0) == (PHASE_IDLE, None)
    assert _step(PHASE_IDLE, 11.0, ul=None) == (PHASE_IDLE, None)
    # 触板后的 0 价脏 tick 不能当成"跌破"
    assert _step(PHASE_TOUCHED, 0.0) == (PHASE_TOUCHED, None)


def test_price_equal_to_limit_is_touch_not_break():
    # 同一 tick 不可能同时触板与炸板
    phase, kind = _step(PHASE_IDLE, 11.0)
    assert kind == "touch"
    phase, kind = _step(phase, 11.0)
    assert (phase, kind) == (PHASE_TOUCHED, None)


def test_price_epsilon_boundary():
    # 差 0.5e-6（在容差内）算触板；差 2e-6 算跌破
    assert _step(PHASE_IDLE, 11.0 - 5e-7)[1] == "touch"
    assert _step(PHASE_TOUCHED, 11.0 - 2e-6)[1] == "break"

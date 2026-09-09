"""三条件识别引擎：涨幅>8% / 开盘封板 / 连板。纯逻辑 + per-symbol 跨日状态。

去重：每只股票每种条件当日只报首次命中。reset() 日初清空。
"""

from .codes import to_ts_code
from .models import AlertKind, QuoteAlert, QuoteTick

PCT_CHANGE_THRESHOLD = 0.08


class QuoteConditionEngine:
    def __init__(self, prev_limit_up: dict[str, int] | None = None):
        self._prev_limit_up = prev_limit_up or {}
        self._reported: dict[str, set[AlertKind]] = {}

    def set_prev_limit_up(self, mapping: dict[str, int]) -> None:
        """Update the previous-day limit-up mapping (public setter for startup wiring)."""
        self._prev_limit_up = mapping

    def reset(self) -> None:
        self._reported = {}

    def evaluate(self, tick: QuoteTick) -> list[QuoteAlert]:
        reported = self._reported.setdefault(tick.code, set())
        pct = (tick.price / tick.pre_close - 1) if tick.pre_close > 0 else 0.0
        alerts: list[QuoteAlert] = []

        if AlertKind.PCT_CHANGE not in reported and tick.pre_close > 0 and pct > PCT_CHANGE_THRESHOLD:
            reported.add(AlertKind.PCT_CHANGE)
            alerts.append(QuoteAlert(code=tick.code, kind=AlertKind.PCT_CHANGE,
                                     price=tick.price, pct=pct, time=tick.time))

        if AlertKind.OPEN_BOARD not in reported and tick.open > 0 and tick.upper_limit > 0 and tick.open >= tick.upper_limit:
            reported.add(AlertKind.OPEN_BOARD)
            alerts.append(QuoteAlert(code=tick.code, kind=AlertKind.OPEN_BOARD,
                                     price=tick.price, pct=pct, time=tick.time))

        prev = self._prev_limit_up.get(to_ts_code(tick.code))
        if (AlertKind.CONSECUTIVE not in reported and prev is not None
                and tick.upper_limit > 0 and tick.price >= tick.upper_limit):
            reported.add(AlertKind.CONSECUTIVE)
            alerts.append(QuoteAlert(code=tick.code, kind=AlertKind.CONSECUTIVE,
                                     price=tick.price, pct=pct,
                                     limit_times=prev + 1, time=tick.time))

        return alerts

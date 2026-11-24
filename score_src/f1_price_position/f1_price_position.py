"""F1 价格底部位置（3 个字段，日频）。

T 为当前交易日，按用户确认口径只把公式中的 Close 换成前一交易日收盘价：
- f1_ma120_dev      = Close_{T-1} / Mean(Close, 120) - 1
- f1_close_rank120  = (Close_{T-1} - Min(Low, 120)) / (Max(High, 120) - Min(Low, 120))
- f1_close_pctile120= ts_rank(Close_{T-1}, 120) / 120（并列按半档）

MA120、最高价和最低价窗口仍为含当日的 120 个交易日；
pctile 的 close 序列整体后移一日，覆盖 T-120..T-1。窗口内并列按半档。

性能说明：ts_rank 使用 pandas 向量化滚动排名（等价于逐窗口半档排名除以窗口长度），
输出使用列式 stack 组装，避免逐股票/逐字段的 Python 循环。
"""
import numpy as np
import pandas as pd

WINDOW = 120


class Factor:
    """F1 三个字段一次返回。"""

    def __init__(self, data_loader):
        self.dl = data_loader

    @staticmethod
    def _to_frames(panel: dict, fields: list, universe: list) -> dict:
        frames = {}
        for field in fields:
            frame = panel[field].copy()
            frame.index = pd.to_datetime(
                pd.Index(frame.index).astype(str), errors="coerce"
            )
            frames[field] = frame.sort_index().reindex(columns=universe)
        return frames

    @staticmethod
    def _to_long(values: dict, days: list, universe: list) -> pd.DataFrame:
        index = pd.DatetimeIndex([pd.Timestamp(day) for day in days])
        columns = universe
        pieces = {}
        for name, frame in values.items():
            series = frame.reindex(index=index, columns=columns).stack()
            series.index.names = ["date", "symbol"]
            pieces[name] = series
        return pd.DataFrame(pieces).reset_index()

    def compute(self, *, start_date: str, end_date: str, universe: list[str]):
        days = self.dl.get_trade_calendar(start_date, end_date)
        hist_start = (
            pd.Timestamp(start_date) - pd.Timedelta(days=300)
        ).strftime("%Y%m%d")
        panel = self.dl.load_daily_panel(
            ["close", "high", "low"], hist_start, end_date, stock_codes=universe
        )
        frames = self._to_frames(panel, ["close", "high", "low"], universe)
        close = frames["close"]
        high = frames["high"]
        low = frames["low"]

        close_prev = close.shift(1)
        ma120 = close.rolling(WINDOW, min_periods=WINDOW).mean()
        dev = close_prev / ma120 - 1.0

        low120 = low.rolling(WINDOW, min_periods=WINDOW).min()
        high120 = high.rolling(WINDOW, min_periods=WINDOW).max()
        rank120 = (close_prev - low120) / (high120 - low120)

        pctile120 = close_prev.rolling(WINDOW, min_periods=WINDOW).rank(
            method="average", pct=True
        )

        return self._to_long(
            {
                "f1_ma120_dev": dev,
                "f1_close_rank120": rank120,
                "f1_close_pctile120": pctile120,
            },
            days,
            universe,
        )
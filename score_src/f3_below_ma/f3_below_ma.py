"""F3 前一日最高价相对其 5 日收盘均线的比值（日频，单字段）。

T 为当前交易日，T-1 为上一交易日：
- f3_below_ma = High_{T-1} / MA5_{T-1}
  MA5_{T-1} = 截至 T-1（含 T-1）的 5 个收盘价简单平均

比值 < 1 表示前一日最高价仍在 5 日均线下方；> 1 表示已站上均线。
分母 MA5 为 0、NaN、inf 或非正，或分子 High 不可用时输出 NaN，
不做 0/1 兜底，也不改变公式含义。
"""
import numpy as np
import pandas as pd

WINDOW = 5


class Factor:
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
        pieces = {}
        for name, frame in values.items():
            series = frame.reindex(index=index, columns=universe).stack()
            series.index.names = ["date", "symbol"]
            pieces[name] = series
        return pd.DataFrame(pieces).reset_index()

    def compute(self, *, start_date: str, end_date: str, universe: list[str]):
        days = self.dl.get_trade_calendar(start_date, end_date)
        hist_start = (pd.Timestamp(start_date) - pd.Timedelta(days=20)).strftime(
            "%Y%m%d"
        )
        panel = self.dl.load_daily_panel(
            ["high", "close"], hist_start, end_date, stock_codes=universe
        )
        frames = self._to_frames(panel, ["high", "close"], universe)
        high, close = frames["high"], frames["close"]

        prev_high = high.shift(1)
        ma5_prev = close.rolling(WINDOW, min_periods=WINDOW).mean().shift(1)

        usable = (
            np.isfinite(prev_high)
            & (prev_high > 0.0)
            & np.isfinite(ma5_prev)
            & (ma5_prev > 0.0)
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = prev_high / ma5_prev
        ratio = ratio.where(usable)

        return self._to_long({"f3_below_ma": ratio}, days, universe)
"""F4 开盘缺口（3 个字段，日频）。

T 为当前交易日，按用户确认口径只把 f4_intraday_ret 的 Close 换成前一交易日收盘价：
- f4_open_gap       = Open_T / Close_{T-1} - 1（保持不变）
- f4_intraday_ret   = Close_{T-1} / Open_T - 1
- f4_open_gap_band  = 1[0.005 < f4_open_gap < 0.03]（保持不变）

性能说明：整表向量化计算，输出使用列式 stack 组装，避免逐股票 Python 循环。
"""
import numpy as np
import pandas as pd

LOW = 0.005
HIGH = 0.03


class Factor:
    """F4 三个字段一次返回。"""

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
        load_start = (
            pd.Timestamp(start_date) - pd.Timedelta(days=30)
        ).strftime("%Y%m%d")
        panel = self.dl.load_daily_panel(
            ["open", "close"], load_start, end_date, stock_codes=universe
        )
        frames = self._to_frames(panel, ["open", "close"], universe)
        open_t = frames["open"]
        close_t = frames["close"]
        close_prev = close_t.shift(1)

        valid = np.isfinite(open_t) & np.isfinite(close_prev)
        with np.errstate(divide="ignore", invalid="ignore"):
            gap = open_t / close_prev.where(close_prev != 0.0) - 1.0
            intraday = close_prev / open_t.where(open_t != 0.0) - 1.0
        gap = gap.where(valid & (close_prev != 0.0))
        intraday = intraday.where(valid & (open_t != 0.0))

        band = pd.DataFrame(
            np.where(
                np.isfinite(gap),
                np.where((gap > LOW) & (gap < HIGH), 1.0, 0.0),
                np.nan,
            ),
            index=gap.index,
            columns=gap.columns,
        )

        return self._to_long(
            {
                "f4_open_gap": gap,
                "f4_intraday_ret": intraday,
                "f4_open_gap_band": band,
            },
            days,
            universe,
        )
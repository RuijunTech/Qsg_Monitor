"""F3 前一日 K 线状态与回踩（3 个字段，日频）。

T 为当前交易日，T-1 为上一交易日：
- f3_below_ma       = 1[High_{T-1} < MA5_{T-1}]
- f3_yin            = 1[Close_{T-1} < Open_{T-1}]
- f3_pullback_ratio = Close_{T-1} / LimitClose，LimitClose 取 T-2 或 T-3
                      中最近一次涨停的涨停收盘价

MA5 与阴阳线读取日频 open/high/close；涨停价由逐笔快照的 PreClose
按板块涨跌幅派生（主板 10%、创业板/科创板 20%、北交所 30%），
来源不含 ST 标记，ST 的 5% 限制无法识别。
"""
import contextlib
import math
from decimal import Decimal, ROUND_HALF_UP

import numpy as np
import pandas as pd

TICK_FIELDS = ["Price", "Time", "Open", "High", "Low", "PreClose"]


def _to_qlib_code(value) -> str:
    text = str(value)
    if "." not in text:
        return text
    left, right = text.split(".", 1)
    exchange = right.upper()
    if exchange in ("SH", "SS", "XSHG"):
        exchange = "SH"
    elif exchange in ("SZ", "XSHE"):
        exchange = "SZ"
    elif exchange in ("BJ", "BSE"):
        exchange = "BJ"
    return f"{exchange}{left.zfill(6)}"


def _limit_rate(code: str) -> str:
    if code.startswith("SZ300") or code.startswith("SZ301"):
        return "1.2"
    if code.startswith("SH688") or code.startswith("SH689"):
        return "1.2"
    if code.startswith("BJ"):
        return "1.3"
    return "1.1"


def _limit_price(pre_close: float, rate: str) -> float:
    if not math.isfinite(pre_close) or pre_close <= 0.0:
        return np.nan
    pc = Decimal(str(round(float(pre_close), 2)))
    return float(
        (pc * Decimal(rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def _iter_batches(iterator):
    if hasattr(iterator, "close"):
        with contextlib.closing(iterator) as batches:
            yield from batches
    else:
        yield from iterator


def _as_frame(batch) -> pd.DataFrame:
    if batch is None:
        return pd.DataFrame()
    if isinstance(batch, pd.DataFrame):
        return batch
    if hasattr(batch, "to_pandas"):
        return batch.to_pandas()
    return pd.DataFrame(batch)


def _num(frame: pd.DataFrame, column: str) -> pd.Series:
    if column not in frame.columns:
        return pd.Series(np.nan, index=frame.index, dtype="float64")
    return pd.to_numeric(frame[column], errors="coerce")


class Factor:
    """F3 三个字段一次返回。"""

    def __init__(self, data_loader):
        self.dl = data_loader

    def _accumulate(self, state: dict, batch) -> None:
        frame = _as_frame(batch)
        if frame.empty:
            return
        if "code" not in frame.columns:
            if "symbol" not in frame.columns:
                return
            frame = frame.copy()
            frame["code"] = frame["symbol"].map(_to_qlib_code)
        price = _num(frame, "Price")
        pre_close = _num(frame, "PreClose")
        valid = price.notna() & (price > 0)
        frame = frame.loc[valid].copy()
        if frame.empty:
            return
        frame["Price"] = price.loc[frame.index]
        frame["PreClose"] = pre_close.loc[frame.index]
        for code, sub in frame.groupby("code", sort=False):
            st = state.get(code)
            if st is None:
                continue
            st["close"] = float(sub["Price"].iloc[-1])
            pcs = sub["PreClose"][sub["PreClose"] > 0]
            if len(pcs):
                st["pre_close"] = float(pcs.iloc[-1])

    @staticmethod
    def _safe_div(num: float, den: float) -> float:
        if not (math.isfinite(num) and math.isfinite(den)) or den == 0.0:
            return np.nan
        return num / den

    def compute(self, *, start_date: str, end_date: str, universe: list[str]):
        days = self.dl.get_trade_calendar(start_date, end_date)
        hist_start = (pd.Timestamp(start_date) - pd.Timedelta(days=40)).strftime(
            "%Y%m%d"
        )
        panel = self.dl.load_daily_panel(
            ["open", "high", "close"], hist_start, end_date, stock_codes=universe
        )

        def aligned(field: str) -> pd.DataFrame:
            frame = panel[field].copy()
            frame.index = pd.to_datetime(
                pd.Index(frame.index).astype(str), errors="coerce"
            )
            return frame.sort_index().reindex(columns=universe)

        open_px = aligned("open")
        high_px = aligned("high")
        close_px = aligned("close")
        prev_open = open_px.shift(1)
        prev_high = high_px.shift(1)
        prev_close = close_px.shift(1)
        ma5_prev = close_px.rolling(5, min_periods=5).mean().shift(1)

        yin_valid = prev_close.notna() & prev_open.notna()
        below_valid = prev_high.notna() & ma5_prev.notna()
        yin = (prev_close < prev_open).astype("float64").where(yin_valid)
        below = (prev_high < ma5_prev).astype("float64").where(below_valid)

        all_days = self.dl.get_trade_calendar(hist_start, end_date)
        position = {day: i for i, day in enumerate(all_days)}
        needed = set()
        for day in days:
            idx = position.get(day)
            if idx is not None:
                needed.update(all_days[max(idx - 3, 0) : idx])

        summaries: dict[str, dict] = {}
        for hist_day in all_days:
            if hist_day not in needed:
                continue
            state = {
                code: {"close": np.nan, "pre_close": np.nan} for code in universe
            }
            iterator = self.dl.iter_raw_tick(
                hist_day, TICK_FIELDS, stock_codes=universe
            )
            for batch in _iter_batches(iterator):
                self._accumulate(state, batch)
            summaries[hist_day] = state

        rows = []
        for day in days:
            stamp = pd.Timestamp(day)
            idx = position.get(day)
            prior = all_days[idx - 3 : idx] if idx is not None else []
            prior_limits = [
                {
                    code: _limit_price(
                        summaries.get(d, {}).get(code, {}).get(
                            "pre_close", np.nan
                        ),
                        _limit_rate(code),
                    )
                    for code in universe
                }
                for d in prior
            ]
            for code in universe:
                pullback = np.nan
                records = [summaries.get(d, {}).get(code, {}) for d in prior]
                if len(prior) == 3 and math.isfinite(
                    records[2].get("close", np.nan)
                ):
                    limit_closes = {}
                    for pos, rec in enumerate(records):
                        lim = prior_limits[pos].get(code, np.nan)
                        if math.isfinite(lim) and math.isfinite(
                            rec.get("close", np.nan)
                        ):
                            if rec["close"] >= lim - 1e-06:
                                limit_closes[pos] = rec["close"]
                    earlier = sorted(p for p in limit_closes if p < 2)
                    if earlier:
                        pullback = self._safe_div(
                            records[2]["close"], limit_closes[earlier[-1]]
                        )
                rows.append(
                    {
                        "date": stamp,
                        "symbol": code,
                        "f3_below_ma": float(below.at[stamp, code])
                        if stamp in below.index and code in below.columns
                        else np.nan,
                        "f3_yin": float(yin.at[stamp, code])
                        if stamp in yin.index and code in yin.columns
                        else np.nan,
                        "f3_pullback_ratio": pullback,
                    }
                )
        return pd.DataFrame(rows)
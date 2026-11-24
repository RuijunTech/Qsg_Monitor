"""F2 近 3 个已完成交易日涨停状态（3 个字段，日频）。

T 为当前交易日，窗口为 T-3..T-1：
- f2_limit_pos      = 涨停日收盘价 / Max(High, T-3..T-1)
- f2_has_limit_3d   = 1[T-3..T-1 内存在涨停]
- f2_limit_days_ago = 最近一次涨停距今交易日数（1=昨日，2=前日，3=前三日），
                      无涨停为缺失

逐笔来源没有存储涨停价，按交易所口径用 PreClose 与板块涨跌幅派生
（主板 10%、创业板/科创板 20%、北交所 30%；PreClose 先四舍五入到分，
再按 ROUND_HALF_UP 乘涨幅）。来源不含 ST 标记，ST 的 5% 限制无法识别。
每个交易日的 OHLC 与昨收由当日有效快照（Price>0）汇总。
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
    """F2 三个字段一次返回。"""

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
        high = _num(frame, "High")
        pre_close = _num(frame, "PreClose")
        valid = price.notna() & (price > 0)
        frame = frame.loc[valid].copy()
        if frame.empty:
            return
        frame["Price"] = price.loc[frame.index]
        frame["High"] = high.loc[frame.index]
        frame["PreClose"] = pre_close.loc[frame.index]
        for code, sub in frame.groupby("code", sort=False):
            st = state.get(code)
            if st is None:
                continue
            st["close"] = float(sub["Price"].iloc[-1])
            highs = sub["High"][sub["High"] > 0]
            day_high = float(highs.max()) if len(highs) else float(sub["Price"].max())
            st["high"] = (
                day_high if math.isnan(st["high"]) else max(st["high"], day_high)
            )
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
        hist_start = (pd.Timestamp(start_date) - pd.Timedelta(days=30)).strftime(
            "%Y%m%d"
        )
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
                code: {"high": np.nan, "close": np.nan, "pre_close": np.nan}
                for code in universe
            }
            iterator = self.dl.iter_raw_tick(
                hist_day, TICK_FIELDS, stock_codes=universe
            )
            for batch in _iter_batches(iterator):
                self._accumulate(state, batch)
            summaries[hist_day] = state

        rows = []
        for day in days:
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
                records = [summaries.get(d, {}).get(code, {}) for d in prior]
                complete = len(prior) == 3 and all(
                    math.isfinite(rec.get("close", np.nan)) for rec in records
                )
                f2_has = 0.0 if complete else np.nan
                f2_days_ago = np.nan
                f2_limit_pos = np.nan
                limit_closes = {}
                for pos, rec in enumerate(records):
                    lim = prior_limits[pos].get(code, np.nan)
                    if math.isfinite(lim) and math.isfinite(rec.get("close", np.nan)):
                        if rec["close"] >= lim - 1e-06:
                            limit_closes[pos] = rec["close"]
                highs = [r.get("high", np.nan) for r in records]
                window_max_high = (
                    float(np.nanmax(highs))
                    if any(math.isfinite(h) for h in highs)
                    else np.nan
                )
                if complete and limit_closes:
                    pos = max(limit_closes)
                    f2_has = 1.0
                    f2_days_ago = float(3 - pos)
                    f2_limit_pos = self._safe_div(
                        limit_closes[pos], window_max_high
                    )
                rows.append(
                    {
                        "date": pd.Timestamp(day),
                        "symbol": code,
                        "f2_limit_pos": f2_limit_pos,
                        "f2_has_limit_3d": f2_has,
                        "f2_limit_days_ago": f2_days_ago,
                    }
                )
        return pd.DataFrame(rows)
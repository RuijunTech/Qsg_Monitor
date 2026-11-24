#!/usr/bin/env python3
"""把 `data/daily_k_150d.parquet` 适配成因子代码用的 data_loader。

因子代码（`score_src/*`）只依赖四个方法：
``get_trade_calendar`` / ``load_daily_panel``（f5/f6 另有 `iter_raw_tick`，本适配器不提供）。

为什么需要它：`StandardEvalDataLoader.load_daily_panel` 的默认 H5/tick 日频源
只聚合 open/high/low/close/volume/turnover/vwap，**served 不到 `pre_close`**
（`pre_close` 只挂在 `DATAYES_QUOTE_FIELD_MAP` 上，默认源请求它会抛
`ValueError`）。而 f2 / f3_pullback_ratio 的涨停判定必须以官方前收盘为基准，
所以这里从自带 `PreClose` 的 parquet 取数。

字段映射（因子侧小写 → parquet 列）：

    open → Open      high → High      low → Low       close → Close
    pre_close → PreClose            volume → Volume   amount → Amount

用法::

    from daily_k_loader import DailyKLoader

    dl = DailyKLoader("data/daily_k_150d.parquet")
    dl.get_trade_calendar("20260101", "20261231")        # ["20260105", ...]
    dl.load_daily_panel(["close", "pre_close"], "20260101", "20261231")
    # → {"close": DataFrame[DatetimeIndex × SH600000], "pre_close": ...}
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

#: 因子侧字段名 → parquet 列名。
FIELD_COLUMNS: dict[str, str] = {
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "pre_close": "PreClose",
    "volume": "Volume",
    "amount": "Amount",
}


class DailyKLoaderError(RuntimeError):
    """parquet 缺列 / 日期口径不合法。"""


class DailyKLoader:
    """`daily_k_150d.parquet` 之上的最小 data_loader。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.is_file():
            raise DailyKLoaderError(
                f"日线 parquet 不存在：{self.path}"
                f"（先跑 tools/build_daily_k_parquet.py）"
            )
        frame = pd.read_parquet(self.path)
        required = {"Date", "Symbol", *FIELD_COLUMNS.values()}
        missing = sorted(required - set(frame.columns))
        if missing:
            raise DailyKLoaderError(f"{self.path} 缺少列：{missing}")

        # Date 统一成无横线 YYYYMMDD 字符串（与 get_trade_calendar 同口径），
        # 兼容上游误写成 2026-11-20 的情况。
        dates = frame["Date"].astype(str).str.replace("-", "", regex=False)
        frame = frame.assign(Date=dates)
        self._frame = frame
        self._days: list[str] = sorted(dates.unique())
        self._symbols: list[str] = sorted(frame["Symbol"].astype(str).unique())

    # ---- 与 BaseDataLoader 同形 ----

    @property
    def days(self) -> list[str]:
        return list(self._days)

    @property
    def symbols(self) -> list[str]:
        return list(self._symbols)

    def get_trade_calendar(self, start_date: str, end_date: str) -> list[str]:
        """[start, end] 内的交易日（YYYYMMDD，升序）。"""
        lo = str(start_date).replace("-", "")
        hi = str(end_date).replace("-", "")
        return [d for d in self._days if lo <= d <= hi]

    def load_daily_panel(
        self,
        fields: list[str],
        start_date: str,
        end_date: str,
        stock_codes: list[str] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """``{field: DataFrame[DatetimeIndex × code]}``，缺失单元格保持 NaN。"""
        unknown = [f for f in fields if f not in FIELD_COLUMNS]
        if unknown:
            raise DailyKLoaderError(
                f"不支持的日频字段 {unknown}；可用：{sorted(FIELD_COLUMNS)}"
            )
        days = self.get_trade_calendar(start_date, end_date)
        columns = list(stock_codes) if stock_codes is not None else self._symbols
        index = pd.to_datetime(pd.Index(days), format="%Y%m%d", errors="coerce")

        if not days:
            empty = pd.DataFrame(index=index, columns=columns, dtype="float64")
            return {f: empty.copy() for f in fields}

        sub = self._frame[self._frame["Date"].isin(set(days))]
        out: dict[str, pd.DataFrame] = {}
        for field in fields:
            column = FIELD_COLUMNS[field]
            wide = sub.pivot_table(
                index="Date", columns="Symbol", values=column, aggfunc="last"
            )
            wide.index = pd.to_datetime(
                pd.Index(wide.index.astype(str)), format="%Y%m%d", errors="coerce"
            )
            out[field] = (
                wide.sort_index()
                .reindex(index=index, columns=columns)
                .astype("float64")
            )
        return out

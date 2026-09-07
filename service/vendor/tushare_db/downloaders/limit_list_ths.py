"""Downloader for Tushare limit_list_ths (同花顺涨跌停榜单)."""

from __future__ import annotations

import json
from datetime import date
from typing import Iterable

import pandas as pd

from .base import BaseDownloader


class LimitListThsDownloader(BaseDownloader):
    """Download all documented limit-list categories date by date."""

    api_name = "limit_list_ths"
    doc_id = 355
    max_rows = 4000
    actual_start = "2023-11-01"
    rpm_limit = 500
    daily_limit = None
    fields = (
        "trade_date,ts_code,name,price,pct_chg,open_num,lu_desc,limit_type,"
        "tag,status,first_lu_time,last_lu_time,first_ld_time,last_ld_time,"
        "limit_order,limit_amount,turnover_rate,free_float,lu_limit_order,"
        "limit_up_suc_rate,turnover,rise_rate,sum_float,market_type"
    )
    unique_key = ["trade_date", "ts_code", "limit_type"]

    # These are the five values documented by Tushare.  The default is all
    # categories; callers can pass --limit-type to restrict the download.
    DEFAULT_LIMIT_TYPES = ("涨停池", "连扳池", "冲刺涨停", "炸板池", "跌停池")
    DEFAULT_MARKETS = ("HS", "GEM", "STAR")
    _string_columns = (
        "trade_date",
        "ts_code",
        "name",
        "lu_desc",
        "limit_type",
        "tag",
        "status",
        "first_lu_time",
        "last_lu_time",
        "first_ld_time",
        "last_ld_time",
        "market_type",
    )
    _numeric_columns = [
        "price",
        "pct_chg",
        "open_num",
        "limit_order",
        "limit_amount",
        "turnover_rate",
        "free_float",
        "lu_limit_order",
        "limit_up_suc_rate",
        "turnover",
        "rise_rate",
        "sum_float",
    ]
    _integer_columns = ["open_num"]

    def __init__(
        self,
        *args,
        ts_codes: Iterable[str] | None = None,
        limit_types: Iterable[str] | None = None,
        markets: Iterable[str] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.ts_codes = self._clean_values(ts_codes)
        self.limit_types = self._clean_values(limit_types) or list(self.DEFAULT_LIMIT_TYPES)
        self.markets = self._clean_values(markets)

    @staticmethod
    def _clean_values(values: Iterable[str] | None) -> list[str]:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            cleaned = str(value).strip()
            if cleaned and cleaned not in seen:
                result.append(cleaned)
                seen.add(cleaned)
        return result

    def iter_dates(self, start_date: str, end_date: str):
        calendar_path = self.state_root / "trade_dates.json"
        if calendar_path.exists():
            with calendar_path.open("r", encoding="utf-8") as handle:
                values = json.load(handle)
            for value in values:
                if start_date <= value <= end_date:
                    yield value
            return
        yield from super().iter_dates(start_date, end_date)

    def iter_requests(self, start_date: str, end_date: str):
        current = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        while current <= end:
            trade_date = current.strftime("%Y%m%d")
            for limit_type in self.limit_types:
                base = {"trade_date": trade_date, "limit_type": limit_type}
                if self.ts_codes:
                    for ts_code in self.ts_codes:
                        if self.markets:
                            for market in self.markets:
                                yield {**base, "ts_code": ts_code, "market": market}
                        else:
                            yield {**base, "ts_code": ts_code}
                elif self.markets:
                    for market in self.markets:
                        yield {**base, "market": market}
                else:
                    yield base
            current = date.fromordinal(current.toordinal() + 1)

    def split_request(self, params: dict, response_rows: int) -> list[dict]:
        if response_rows < self.max_rows:
            return []
        if params.get("ts_code"):
            return []
        if params.get("market"):
            # A market-specific request can only be safely narrowed by stock.
            return [
                {**params, "ts_code": code}
                for code in self.ts_codes
            ] if self.ts_codes else []

        # The market universe is finite and documented.  It is safe to split
        # a broad request into HS/GEM/STAR even when the caller did not supply
        # a market filter.
        markets = self.markets or list(self.DEFAULT_MARKETS)
        return [{**params, "market": market} for market in markets]

    def normalize(self, frame: pd.DataFrame) -> pd.DataFrame:
        expected = [column for column in self.fields.split(",") if column]
        for column in expected:
            if column not in frame.columns:
                frame[column] = pd.NA
        frame = frame[expected].copy()
        for column in self._string_columns:
            frame[column] = frame[column].astype("string")
        for column in self._numeric_columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        for column in self._integer_columns:
            frame[column] = frame[column].astype("Int64")
        return frame
